"""Live SEC EDGAR smoke test for sec-factpack-mcp.

Verifies real-world XBRL parsing, point-in-time `as_of` discipline,
reverse-DCF math, deterministic claim verification, and 10-K Item 1A
section extraction against live SEC EDGAR APIs (AAPL, MSFT, NVDA).
"""

from __future__ import annotations

import asyncio
import json

from src.models import FalsifiableClaim
from src.service import FactPackService


async def main() -> None:
    svc = FactPackService()
    try:
        print("=== 1. Live Fact Pack: AAPL (with share_price=230.0) ===")
        aapl = await svc.get_company_fact_pack("AAPL", share_price=230.0)
        fq = aapl.financial_quality
        val = aapl.valuation
        print(f"Company: {aapl.meta.company_name} (CIK {aapl.meta.cik})")
        print(f"fact_pack_id: {aapl.meta.fact_pack_id}")
        print(f"Annual points: {len(aapl.annual_series)} | Quarterly points: {len(aapl.quarterly_series)}")
        print(f"Latest 10-K filed: {aapl.meta.latest_10k_filed} | Latest 10-Q filed: {aapl.meta.latest_10q_filed}")
        print(f"Revenue TTM: {fq.revenue_ttm.value:,.0f}" if fq.revenue_ttm.value else "Revenue TTM: None")
        print(f"Gross Margin TTM: {fq.gross_margin_ttm.value:.4f}" if fq.gross_margin_ttm.value is not None else "Gross Margin TTM: None")
        print(f"Operating Margin TTM: {fq.operating_margin_ttm.value:.4f}" if fq.operating_margin_ttm.value is not None else "Operating Margin TTM: None")
        print(f"ROIC 5y avg: {fq.roic_5y_avg.value:.4f}" if fq.roic_5y_avg.value is not None else "ROIC 5y avg: None")
        print(f"FCF Margin 5y avg: {fq.fcf_margin_5y_avg.value:.4f}" if fq.fcf_margin_5y_avg.value is not None else "FCF Margin 5y avg: None")
        print(f"Revenue CAGR 5y: {fq.revenue_cagr_5y.value:.4f}" if fq.revenue_cagr_5y.value is not None else "Revenue CAGR 5y: None")
        print(f"Net Debt / EBITDA: {fq.net_debt_to_ebitda.value:.4f}" if fq.net_debt_to_ebitda.value is not None else "Net Debt / EBITDA: None")
        print(f"Share Count Change 5y: {fq.share_count_change_5y.value:.4f}" if fq.share_count_change_5y.value is not None else "Share Count Change 5y: None")
        print(f"FCF TTM: {fq.fcf_ttm.value} ({fq.fcf_ttm.provenance.formula})")
        print(f"Diluted Shares: {val.diluted_shares_latest.value} ({val.diluted_shares_latest.provenance.formula})")
        print(f"Market Cap: {val.market_cap.value} | EV: {val.enterprise_value.value}")
        print(f"Reverse DCF Implied Growth: {val.reverse_dcf_implied_growth.value:.4f}" if val.reverse_dcf_implied_growth.value is not None else f"Reverse DCF Implied Growth: None ({val.reverse_dcf_implied_growth.provenance.formula})")
        print(f"Warnings: {aapl.warnings}")

        assert aapl.meta.cik == "0000320193", f"Unexpected CIK: {aapl.meta.cik}"
        assert len(aapl.annual_series) >= 5, f"Expected >=5 annual points, got {len(aapl.annual_series)}"
        assert fq.revenue_ttm.value and fq.revenue_ttm.value > 200_000_000_000
        assert fq.gross_margin_ttm.value is not None and 0.30 < fq.gross_margin_ttm.value < 0.70
        assert fq.fcf_margin_5y_avg.value is not None and 0.15 < fq.fcf_margin_5y_avg.value < 0.45
        assert val.reverse_dcf_implied_growth.value is not None

        print("\n=== 2. Point-in-Time as_of Test (AAPL as_of=2023-12-31) ===")
        aapl_pit = await svc.get_company_fact_pack("AAPL", as_of="2023-12-31")
        max_filed = max(p.filed for p in aapl_pit.annual_series)
        print(f"as_of=2023-12-31 -> max annual filed={max_filed}, fact_pack_id={aapl_pit.meta.fact_pack_id}")
        assert max_filed <= "2023-12-31", f"Look-ahead leak! {max_filed} > 2023-12-31"
        assert aapl_pit.meta.fact_pack_id != aapl.meta.fact_pack_id

        print("\n=== 3. Deterministic Falsifiable Claims Verification (AAPL) ===")
        claims = [
            FalsifiableClaim(
                id="fc_1",
                claim="Gross margin stays >= 40%",
                metric="gross_margin_ttm",
                operator=">=",
                threshold=0.40,
                on_breach="invalidate",
            ),
            FalsifiableClaim(
                id="fc_2",
                claim="5y FCF margin avg stays >= 20%",
                metric="fcf_margin_5y_avg",
                operator=">=",
                threshold=0.20,
                on_breach="review",
            ),
            FalsifiableClaim(
                id="fc_3",
                claim="Deliberate breach check: revenue CAGR >= 95%",
                metric="revenue_cagr_5y",
                operator=">=",
                threshold=0.95,
                on_breach="review",
            ),
        ]
        report = await svc.verify_falsifiable_claims("AAPL", claims)
        print(
            f"Overall status: {report.overall_status} | "
            f"passed={report.passed_count}, review={report.breached_review_count}, "
            f"invalidate={report.breached_invalidate_count}, unavailable={report.unavailable_count}"
        )
        assert report.overall_status == "review_required"
        assert report.passed_count == 2
        assert report.breached_review_count == 1

        print("\n=== 4. Live 10-K Item 1A Extraction (AAPL) ===")
        sec_res = await svc.get_filing_section("AAPL", form="10-K", section="1A", max_chars=4000)
        print(f"Title: {sec_res.section_title} | Filed: {sec_res.filing_date} | Chars: {sec_res.char_count} | Truncated: {sec_res.truncated}")
        print(f"Preview: {sec_res.text[:250]!r}...")
        assert sec_res.char_count >= 1000, f"Section 1A too short ({sec_res.char_count} chars) — possible TOC hit!"

        print("\n=== 5. Live Multi-Company Compare (MSFT, NVDA) ===")
        cmp_res = await svc.compare_companies(["MSFT", "NVDA"])
        for row in cmp_res["companies"]:
            print(
                f"  {row['ticker']}: rev_ttm={row['metrics']['revenue_ttm']} | "
                f"gm_ttm={row['metrics']['gross_margin_ttm']} | "
                f"roic_5y={row['metrics']['roic_5y_avg']} | "
                f"fcf_5y={row['metrics']['fcf_margin_5y_avg']}"
            )
            assert row["metrics"]["revenue_ttm"] is not None
            assert row["metrics"]["gross_margin_ttm"] is not None

        print("\nALL LIVE SEC EDGAR SMOKE CHECKS PASSED!")
    finally:
        await svc.aclose()


if __name__ == "__main__":
    asyncio.run(main())
