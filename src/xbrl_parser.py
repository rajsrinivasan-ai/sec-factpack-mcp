"""Deterministic SEC EDGAR XBRL & submissions parser with strict point-in-time filtering."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re
from typing import Any

from src.models import AnnualFinancialPoint, FilingRecord, QuarterlyFinancialPoint
from src.sec_client import SecEdgarClient

ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A"}
QUARTERLY_FORMS = {"10-Q", "10-Q/A", "10-K", "10-K/A"}

# Ordered US-GAAP tag fallback lists per normalized financial line item.
FLOW_TAGS: dict[str, list[tuple[str, str]]] = {
    "revenue": [
        ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
        ("us-gaap", "Revenues"),
        ("us-gaap", "SalesRevenueNet"),
        ("us-gaap", "SalesRevenueGoodsNet"),
        ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
    ],
    "gross_profit": [
        ("us-gaap", "GrossProfit"),
    ],
    "cost_of_revenue": [
        ("us-gaap", "CostOfGoodsAndServicesSold"),
        ("us-gaap", "CostOfRevenue"),
        ("us-gaap", "CostOfGoodsSold"),
    ],
    "operating_income": [
        ("us-gaap", "OperatingIncomeLoss"),
    ],
    "net_income": [
        ("us-gaap", "NetIncomeLoss"),
    ],
    "interest_expense": [
        ("us-gaap", "InterestExpense"),
        ("us-gaap", "InterestExpenseDebt"),
        ("us-gaap", "InterestIncomeExpenseNet"),
    ],
    "income_tax_expense": [
        ("us-gaap", "IncomeTaxExpenseBenefit"),
    ],
    "pretax_income": [
        (
            "us-gaap",
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        ),
        (
            "us-gaap",
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        ),
    ],
    "operating_cash_flow": [
        ("us-gaap", "NetCashProvidedByUsedInOperatingActivities"),
        ("us-gaap", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"),
    ],
    "capex": [
        ("us-gaap", "PaymentsToAcquirePropertyPlantAndEquipment"),
        ("us-gaap", "CapitalExpendituresIncurredButNotYetPaid"),
    ],
    "depreciation_amortization": [
        ("us-gaap", "DepreciationDepletionAndAmortization"),
        ("us-gaap", "DepreciationAndAmortization"),
        ("us-gaap", "Depreciation"),
    ],
}

INSTANT_TAGS: dict[str, list[tuple[str, str]]] = {
    "cash_and_equivalents": [
        ("us-gaap", "CashAndCashEquivalentsAtCarryingValue"),
        ("us-gaap", "CashCashEquivalentsAndShortTermInvestments"),
    ],
    "stockholders_equity": [
        ("us-gaap", "StockholdersEquity"),
        (
            "us-gaap",
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        ),
    ],
}

DEBT_COMPONENT_TAGS: dict[str, list[tuple[str, str]]] = {
    "long_term_noncurrent": [("us-gaap", "LongTermDebtNoncurrent")],
    "long_term_current": [("us-gaap", "LongTermDebtCurrent")],
    "short_term": [
        ("us-gaap", "ShortTermBorrowings"),
        ("us-gaap", "CommercialPaper"),
    ],
    "debt_current_fallback": [("us-gaap", "DebtCurrent")],
    "long_term_fallback": [("us-gaap", "LongTermDebt")],
}

SHARES_FLOW_TAGS: list[tuple[str, str]] = [
    ("us-gaap", "WeightedAverageNumberOfDilutedSharesOutstanding"),
]

SHARES_INSTANT_TAGS: list[tuple[str, str]] = [
    ("dei", "EntityCommonStockSharesOutstanding"),
    ("us-gaap", "CommonStockSharesOutstanding"),
]


@dataclass(frozen=True)
class _ParsedFact:
    taxonomy: str
    tag: str
    val: float
    end: str
    end_date: date
    start: str | None
    start_date: date | None
    filed: str
    form: str
    accn: str | None
    fy: int | None
    fp: str | None

    @property
    def duration_days(self) -> int | None:
        if self.start_date is None:
            return None
        return (self.end_date - self.start_date).days

    @property
    def full_tag(self) -> str:
        return f"{self.taxonomy}:{self.tag}"


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_as_of(as_of: str | None) -> str | None:
    """Validate optional point-in-time cutoff date in strict YYYY-MM-DD ISO format."""
    if as_of is None:
        return None
    if not isinstance(as_of, str):
        raise ValueError(f"Invalid as_of date {as_of!r}: expected YYYY-MM-DD string")
    cleaned = as_of.strip()
    if not _ISO_DATE_RE.match(cleaned):
        raise ValueError(f"Invalid as_of date {as_of!r}: expected YYYY-MM-DD")
    try:
        date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid as_of date {as_of!r}: {exc}") from exc
    return cleaned


def _parse_iso_date(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _fiscal_year_from_end_date(end_dt: date) -> int:
    """Assign a stable fiscal year label for a period end date (handles 52/53-week Jan endings)."""
    if end_dt.month == 1 and end_dt.day <= 10:
        return end_dt.year - 1
    return end_dt.year


def extract_filings_from_submissions(
    submissions: dict[str, Any],
    cik: str,
    forms: list[str] | None = None,
    limit: int = 20,
    as_of: str | None = None,
) -> list[FilingRecord]:
    """Extract SEC filing records from submissions JSON with strict as_of point-in-time filtering."""
    as_of = validate_as_of(as_of)
    if limit < 1:
        return []
    recent = submissions.get("filings", {}).get("recent", {})
    if not isinstance(recent, dict):
        return []

    form_list = recent.get("form") or []
    filing_dates = recent.get("filingDate") or []
    report_dates = recent.get("reportDate") or []
    accession_nos = recent.get("accessionNumber") or []
    primary_docs = recent.get("primaryDocument") or []
    primary_descs = recent.get("primaryDocDescription") or []

    allowed_forms = {f.strip().upper() for f in forms} if forms else None
    count = min(len(form_list), len(filing_dates), len(accession_nos), len(primary_docs))

    records: list[FilingRecord] = []
    for idx in range(count):
        form = str(form_list[idx] or "").strip()
        filing_date = str(filing_dates[idx] or "").strip()
        accession_no = str(accession_nos[idx] or "").strip()
        primary_doc = str(primary_docs[idx] or "").strip()
        if not form or not filing_date or not accession_no or not primary_doc:
            continue

        # Strict point-in-time cutoff: drop any filing after as_of
        if as_of is not None and filing_date > as_of:
            continue

        if allowed_forms is not None and form.upper() not in allowed_forms:
            continue

        report_date = (
            str(report_dates[idx]).strip()
            if idx < len(report_dates) and report_dates[idx]
            else None
        )
        primary_desc = (
            str(primary_descs[idx]).strip()
            if idx < len(primary_descs) and primary_descs[idx]
            else None
        )

        records.append(
            FilingRecord(
                form=form,
                filing_date=filing_date,
                report_date=report_date,
                accession_no=accession_no,
                primary_document=primary_doc,
                primary_doc_description=primary_desc,
                edgar_url=SecEdgarClient.build_edgar_url(cik, accession_no, primary_doc),
            )
        )

    records.sort(key=lambda r: (r.filing_date, r.accession_no), reverse=True)
    return records[:limit]


def _extract_tag_facts(
    company_facts: dict[str, Any],
    taxonomy: str,
    tag: str,
    unit_kind: str = "USD",
    as_of: str | None = None,
) -> list[_ParsedFact]:
    """Extract all valid facts for one XBRL tag, strictly dropping any fact with filed > as_of."""
    as_of = validate_as_of(as_of)
    facts_root = company_facts.get("facts", {})
    if not isinstance(facts_root, dict):
        return []
    tag_obj = facts_root.get(taxonomy, {}).get(tag)
    if not isinstance(tag_obj, dict):
        return []
    units_map = tag_obj.get("units", {})
    if not isinstance(units_map, dict) or not units_map:
        return []

    raw_items: list[dict[str, Any]] = []
    if unit_kind == "shares":
        raw_items = units_map.get("shares") or []
    else:
        if "USD" in units_map:
            raw_items = units_map["USD"] or []
        else:
            # Fallback to first currency-like unit (e.g. EUR, CAD) if USD absent
            for unit_name, items in units_map.items():
                if unit_name != "shares" and "/" not in unit_name and items:
                    raw_items = items
                    break

    parsed: list[_ParsedFact] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        filed = str(item.get("filed") or "").strip()
        if not filed:
            continue
        # Strict point-in-time filter: never leak facts filed after as_of
        if as_of is not None and filed > as_of:
            continue

        val = item.get("val")
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            continue

        end_str = str(item.get("end") or "").strip()
        end_dt = _parse_iso_date(end_str)
        if end_dt is None:
            continue

        start_raw = item.get("start")
        start_str = str(start_raw).strip() if start_raw else None
        start_dt = _parse_iso_date(start_str) if start_str else None

        form = str(item.get("form") or "").strip().upper()
        accn = str(item.get("accn")).strip() if item.get("accn") else None
        fy_raw = item.get("fy")
        fy = int(fy_raw) if isinstance(fy_raw, int) and not isinstance(fy_raw, bool) else None
        fp = str(item.get("fp")).strip().upper() if item.get("fp") else None

        parsed.append(
            _ParsedFact(
                taxonomy=taxonomy,
                tag=tag,
                val=float(val),
                end=end_str[:10],
                end_date=end_dt,
                start=start_str[:10] if start_str else None,
                start_date=start_dt,
                filed=filed[:10],
                form=form,
                accn=accn,
                fy=fy,
                fp=fp,
            )
        )

    return parsed


def _is_better_fact(candidate: _ParsedFact, existing: _ParsedFact, preferred_forms: set[str]) -> bool:
    """Choose latest-filed fact (preferring preferred_forms when filed dates tie)."""
    cand_pref = 1 if candidate.form in preferred_forms else 0
    exist_pref = 1 if existing.form in preferred_forms else 0
    return (candidate.filed, cand_pref, candidate.accn or "") > (
        existing.filed,
        exist_pref,
        existing.accn or "",
    )


def _select_annual_flow_by_fy(
    company_facts: dict[str, Any],
    tag_list: list[tuple[str, str]],
    unit_kind: str,
    as_of: str | None,
) -> dict[int, _ParsedFact]:
    """Select best annual (330-390 day) flow fact per fiscal year across tag fallback priority."""
    best_by_fy: dict[int, _ParsedFact] = {}

    for taxonomy, tag in tag_list:
        facts = _extract_tag_facts(
            company_facts, taxonomy, tag, unit_kind=unit_kind, as_of=as_of
        )
        per_tag_fy: dict[int, _ParsedFact] = {}
        for fact in facts:
            if fact.form not in ANNUAL_FORMS:
                continue
            dur = fact.duration_days
            if dur is None or not (330 <= dur <= 390):
                continue
            fy_key = _fiscal_year_from_end_date(fact.end_date)
            prev = per_tag_fy.get(fy_key)
            if prev is None or _is_better_fact(fact, prev, {"10-K", "10-K/A"}):
                per_tag_fy[fy_key] = fact

        # Higher-priority tags fill fiscal years first; lower-priority tags fill gaps
        for fy_key, fact in per_tag_fy.items():
            if fy_key not in best_by_fy:
                best_by_fy[fy_key] = fact

    return best_by_fy


def _collect_instant_facts(
    company_facts: dict[str, Any],
    tag_list: list[tuple[str, str]],
    unit_kind: str,
    as_of: str | None,
) -> list[list[_ParsedFact]]:
    """Return instant facts grouped by tag priority order."""
    grouped: list[list[_ParsedFact]] = []
    for taxonomy, tag in tag_list:
        facts = _extract_tag_facts(
            company_facts, taxonomy, tag, unit_kind=unit_kind, as_of=as_of
        )
        instants = [f for f in facts if f.start_date is None or f.start_date == f.end_date]
        grouped.append(instants)
    return grouped


def _match_instant_fact(
    grouped_instants: list[list[_ParsedFact]],
    target_end: date,
    preferred_forms: set[str],
    max_day_diff: int = 15,
) -> _ParsedFact | None:
    """Find best matching instant fact within +/- max_day_diff of target_end respecting tag priority."""
    for tag_facts in grouped_instants:
        candidates = [
            f for f in tag_facts if abs((f.end_date - target_end).days) <= max_day_diff
        ]
        if not candidates:
            continue
        # Prefer closest date, preferred form, and latest filed <= as_of
        candidates.sort(
            key=lambda f: (
                -abs((f.end_date - target_end).days),
                1 if f.form in preferred_forms else 0,
                f.filed,
                f.accn or "",
            ),
            reverse=True,
        )
        return candidates[0]
    return None


def _resolve_total_debt(
    debt_pools: dict[str, list[list[_ParsedFact]]],
    target_end: date,
    preferred_forms: set[str],
) -> tuple[float | None, str | None]:
    """Assemble total debt without double-counting noncurrent/current/short-term components."""
    lt_noncurrent = _match_instant_fact(
        debt_pools["long_term_noncurrent"], target_end, preferred_forms
    )
    lt_current = _match_instant_fact(
        debt_pools["long_term_current"], target_end, preferred_forms
    )
    st_borrow = _match_instant_fact(
        debt_pools["short_term"], target_end, preferred_forms
    )
    debt_current_fb = _match_instant_fact(
        debt_pools["debt_current_fallback"], target_end, preferred_forms
    )
    lt_fallback = _match_instant_fact(
        debt_pools["long_term_fallback"], target_end, preferred_forms
    )

    if lt_noncurrent is not None:
        total = lt_noncurrent.val
        tags = [lt_noncurrent.full_tag]
        if lt_current is not None:
            total += lt_current.val
            tags.append(lt_current.full_tag)
            if st_borrow is not None:
                total += st_borrow.val
                tags.append(st_borrow.full_tag)
        elif debt_current_fb is not None:
            total += debt_current_fb.val
            tags.append(debt_current_fb.full_tag)
        elif st_borrow is not None:
            total += st_borrow.val
            tags.append(st_borrow.full_tag)
        return total, "+".join(tags)

    if lt_fallback is not None:
        total = lt_fallback.val
        tags = [lt_fallback.full_tag]
        if st_borrow is not None:
            total += st_borrow.val
            tags.append(st_borrow.full_tag)
        elif debt_current_fb is not None and lt_current is None:
            # LongTermDebt can exclude short-term commercial paper/borrowings
            pass
        return total, "+".join(tags)

    if lt_current is not None or debt_current_fb is not None or st_borrow is not None:
        total = 0.0
        tags = []
        if lt_current is not None:
            total += lt_current.val
            tags.append(lt_current.full_tag)
        elif debt_current_fb is not None:
            total += debt_current_fb.val
            tags.append(debt_current_fb.full_tag)
        if st_borrow is not None and debt_current_fb is None:
            total += st_borrow.val
            tags.append(st_borrow.full_tag)
        return total, "+".join(tags)

    return None, None


def _build_debt_pools(
    company_facts: dict[str, Any], as_of: str | None
) -> dict[str, list[list[_ParsedFact]]]:
    return {
        key: _collect_instant_facts(company_facts, tags, unit_kind="USD", as_of=as_of)
        for key, tags in DEBT_COMPONENT_TAGS.items()
    }


def parse_annual_series(
    company_facts: dict[str, Any],
    as_of: str | None = None,
    max_years: int = 10,
) -> list[AnnualFinancialPoint]:
    """Parse normalized annual financial series from SEC companyfacts JSON."""
    as_of = validate_as_of(as_of)
    flow_by_metric: dict[str, dict[int, _ParsedFact]] = {
        metric: _select_annual_flow_by_fy(company_facts, tags, unit_kind="USD", as_of=as_of)
        for metric, tags in FLOW_TAGS.items()
    }
    shares_flow_by_fy = _select_annual_flow_by_fy(
        company_facts, SHARES_FLOW_TAGS, unit_kind="shares", as_of=as_of
    )

    cash_instants = _collect_instant_facts(
        company_facts, INSTANT_TAGS["cash_and_equivalents"], unit_kind="USD", as_of=as_of
    )
    equity_instants = _collect_instant_facts(
        company_facts, INSTANT_TAGS["stockholders_equity"], unit_kind="USD", as_of=as_of
    )
    shares_instants = _collect_instant_facts(
        company_facts, SHARES_INSTANT_TAGS, unit_kind="shares", as_of=as_of
    )
    debt_pools = _build_debt_pools(company_facts, as_of=as_of)

    # Collect all fiscal years present in primary flow metrics
    anchor_metrics = (
        "revenue",
        "operating_income",
        "net_income",
        "operating_cash_flow",
    )
    all_fys: set[int] = set()
    for metric in anchor_metrics:
        all_fys.update(flow_by_metric[metric].keys())

    if not all_fys:
        return []

    sorted_fys = sorted(all_fys)[-max_years:]
    annual_points: list[AnnualFinancialPoint] = []

    for fy in sorted_fys:
        # Determine anchor period_end / filed / accession_no
        anchor_fact: _ParsedFact | None = None
        for metric in anchor_metrics:
            if fy in flow_by_metric[metric]:
                anchor_fact = flow_by_metric[metric][fy]
                break
        if anchor_fact is None:
            continue

        period_end_date = anchor_fact.end_date
        period_end_str = anchor_fact.end
        latest_filed = anchor_fact.filed
        latest_accn = anchor_fact.accn
        tags_used: dict[str, str] = {}

        def _get_flow(name: str) -> float | None:
            nonlocal latest_filed, latest_accn
            fact = flow_by_metric[name].get(fy)
            if fact is None:
                return None
            tags_used[name] = fact.full_tag
            if fact.filed > latest_filed:
                latest_filed = fact.filed
                latest_accn = fact.accn
            return fact.val

        revenue = _get_flow("revenue")
        gross_profit = _get_flow("gross_profit")
        cost_of_revenue = _get_flow("cost_of_revenue")
        if gross_profit is None and revenue is not None and cost_of_revenue is not None:
            gross_profit = revenue - cost_of_revenue
            tags_used["gross_profit"] = (
                f"derived:{tags_used.get('revenue', 'revenue')}-"
                f"{tags_used.get('cost_of_revenue', 'cost_of_revenue')}"
            )
        tags_used.pop("cost_of_revenue", None)

        operating_income = _get_flow("operating_income")
        net_income = _get_flow("net_income")
        interest_expense = _get_flow("interest_expense")
        income_tax_expense = _get_flow("income_tax_expense")
        pretax_income = _get_flow("pretax_income")
        operating_cash_flow = _get_flow("operating_cash_flow")
        capex = _get_flow("capex")
        da = _get_flow("depreciation_amortization")

        cash_fact = _match_instant_fact(cash_instants, period_end_date, ANNUAL_FORMS, max_day_diff=15)
        cash_val = cash_fact.val if cash_fact else None
        if cash_fact:
            tags_used["cash_and_equivalents"] = cash_fact.full_tag

        equity_fact = _match_instant_fact(equity_instants, period_end_date, ANNUAL_FORMS, max_day_diff=15)
        equity_val = equity_fact.val if equity_fact else None
        if equity_fact:
            tags_used["stockholders_equity"] = equity_fact.full_tag

        total_debt, debt_tag = _resolve_total_debt(debt_pools, period_end_date, ANNUAL_FORMS)
        if debt_tag:
            tags_used["total_debt"] = debt_tag

        shares_fact = shares_flow_by_fy.get(fy)
        if shares_fact is None:
            shares_fact = _match_instant_fact(
                shares_instants, period_end_date, ANNUAL_FORMS, max_day_diff=15
            )
        if shares_fact is None:
            # DEI cover page shares are often dated up to ~45 days after FY end
            shares_fact = _match_instant_fact(
                shares_instants, period_end_date, ANNUAL_FORMS, max_day_diff=45
            )
        diluted_shares = shares_fact.val if shares_fact else None
        if shares_fact:
            tags_used["diluted_shares"] = shares_fact.full_tag

        # Derived metrics
        free_cash_flow = (
            operating_cash_flow - abs(capex)
            if operating_cash_flow is not None and capex is not None
            else None
        )
        ebitda = (
            operating_income + abs(da)
            if operating_income is not None and da is not None
            else None
        )
        net_debt = (
            total_debt - cash_val
            if total_debt is not None and cash_val is not None
            else None
        )

        gross_margin = (
            gross_profit / revenue
            if gross_profit is not None and revenue is not None and revenue > 0
            else None
        )
        operating_margin = (
            operating_income / revenue
            if operating_income is not None and revenue is not None and revenue > 0
            else None
        )
        fcf_margin = (
            free_cash_flow / revenue
            if free_cash_flow is not None and revenue is not None and revenue > 0
            else None
        )

        # ROIC = NOPAT / invested_capital
        roic: float | None = None
        if operating_income is not None and equity_val is not None:
            if (
                income_tax_expense is not None
                and pretax_income is not None
                and pretax_income > 0
            ):
                eff_tax = max(0.0, min(0.35, income_tax_expense / pretax_income))
            else:
                eff_tax = 0.21
            nopat = operating_income * (1.0 - eff_tax)
            debt_for_ic = total_debt if total_debt is not None else 0.0
            cash_for_ic = cash_val if cash_val is not None else 0.0
            invested_capital = max(equity_val + debt_for_ic - cash_for_ic, equity_val)
            if invested_capital > 0:
                roic = nopat / invested_capital

        annual_points.append(
            AnnualFinancialPoint(
                fiscal_year=fy,
                period_end=period_end_str,
                filed=latest_filed,
                accession_no=latest_accn,
                revenue=revenue,
                gross_profit=gross_profit,
                operating_income=operating_income,
                net_income=net_income,
                interest_expense=interest_expense,
                income_tax_expense=income_tax_expense,
                pretax_income=pretax_income,
                operating_cash_flow=operating_cash_flow,
                capex=capex,
                free_cash_flow=free_cash_flow,
                depreciation_amortization=da,
                ebitda=ebitda,
                cash_and_equivalents=cash_val,
                total_debt=total_debt,
                net_debt=net_debt,
                stockholders_equity=equity_val,
                diluted_shares=diluted_shares,
                gross_margin=gross_margin,
                operating_margin=operating_margin,
                fcf_margin=fcf_margin,
                roic=roic,
                tags_used=tags_used,
            )
        )

    annual_points.sort(key=lambda p: p.fiscal_year)
    return annual_points[-max_years:]


def _select_quarterly_flow_by_end(
    company_facts: dict[str, Any],
    tag_list: list[tuple[str, str]],
    unit_kind: str,
    as_of: str | None,
    derive_from_ytd: bool = True,
) -> dict[str, _ParsedFact]:
    """Select single-quarter (70-110 day) flow facts keyed by period_end.

    When ``derive_from_ytd=True``, also derives standalone single-quarter facts
    from cumulative YTD periods (6M-Q1, 9M-6M, FY-9M) when direct single-quarter
    facts are not explicitly reported (common for cash flows & Q4).
    Must be False for non-additive metrics such as weighted-average share counts.
    """
    best_direct: dict[str, _ParsedFact] = {}
    best_derived: dict[str, _ParsedFact] = {}

    for taxonomy, tag in tag_list:
        facts = _extract_tag_facts(
            company_facts, taxonomy, tag, unit_kind=unit_kind, as_of=as_of
        )
        direct_for_tag: dict[str, _ParsedFact] = {}
        # Group cumulative/YTD facts by start date for subtraction derivation
        ytd_by_start: dict[str, dict[str, _ParsedFact]] = {}

        for fact in facts:
            if fact.form not in QUARTERLY_FORMS:
                continue
            dur = fact.duration_days
            if dur is None or fact.start is None:
                continue

            if 70 <= dur <= 110:
                prev = direct_for_tag.get(fact.end)
                if prev is None or _is_better_fact(fact, prev, {"10-Q", "10-Q/A"}):
                    direct_for_tag[fact.end] = fact

            if 70 <= dur <= 390:
                bucket = ytd_by_start.setdefault(fact.start, {})
                prev_ytd = bucket.get(fact.end)
                if prev_ytd is None or _is_better_fact(fact, prev_ytd, QUARTERLY_FORMS):
                    bucket[fact.end] = fact

        for end_str, fact in direct_for_tag.items():
            if end_str not in best_direct:
                best_direct[end_str] = fact

        # Derive standalone quarters from consecutive YTD periods sharing the same FY start
        if derive_from_ytd:
            for _start_str, end_map in ytd_by_start.items():
                ordered = sorted(end_map.values(), key=lambda f: f.end_date)
                for idx in range(1, len(ordered)):
                    curr = ordered[idx]
                    prev = ordered[idx - 1]
                    gap_days = (curr.end_date - prev.end_date).days
                    if not (70 <= gap_days <= 110):
                        continue
                    if curr.end in best_direct or curr.end in best_derived:
                        continue
                    derived_fp = curr.fp
                    if curr.form in ANNUAL_FORMS and (derived_fp == "FY" or not derived_fp):
                        derived_fp = "Q4"
                    best_derived[curr.end] = _ParsedFact(
                        taxonomy=curr.taxonomy,
                        tag=curr.tag,
                        val=curr.val - prev.val,
                        end=curr.end,
                        end_date=curr.end_date,
                        start=prev.end,
                        start_date=prev.end_date,
                        filed=max(curr.filed, prev.filed),
                        form=curr.form,
                        accn=curr.accn,
                        fy=_fiscal_year_from_end_date(curr.end_date),
                        fp=derived_fp,
                    )

    merged = dict(best_derived)
    merged.update(best_direct)
    return merged


def parse_quarterly_series(
    company_facts: dict[str, Any],
    as_of: str | None = None,
    max_quarters: int = 12,
) -> list[QuarterlyFinancialPoint]:
    """Parse normalized single-quarter financial series from SEC companyfacts JSON."""
    as_of = validate_as_of(as_of)
    q_flow_metrics = (
        "revenue",
        "gross_profit",
        "cost_of_revenue",
        "operating_income",
        "net_income",
        "operating_cash_flow",
        "capex",
    )
    flow_by_metric: dict[str, dict[str, _ParsedFact]] = {
        metric: _select_quarterly_flow_by_end(
            company_facts, FLOW_TAGS[metric], unit_kind="USD", as_of=as_of
        )
        for metric in q_flow_metrics
    }
    shares_flow_by_end = _select_quarterly_flow_by_end(
        company_facts,
        SHARES_FLOW_TAGS,
        unit_kind="shares",
        as_of=as_of,
        derive_from_ytd=False,
    )

    cash_instants = _collect_instant_facts(
        company_facts, INSTANT_TAGS["cash_and_equivalents"], unit_kind="USD", as_of=as_of
    )
    equity_instants = _collect_instant_facts(
        company_facts, INSTANT_TAGS["stockholders_equity"], unit_kind="USD", as_of=as_of
    )
    shares_instants = _collect_instant_facts(
        company_facts, SHARES_INSTANT_TAGS, unit_kind="shares", as_of=as_of
    )
    debt_pools = _build_debt_pools(company_facts, as_of=as_of)

    anchor_metrics = ("revenue", "operating_income", "net_income", "operating_cash_flow")
    all_ends: set[str] = set()
    for metric in anchor_metrics:
        all_ends.update(flow_by_metric[metric].keys())

    if not all_ends:
        return []

    sorted_ends = sorted(all_ends)[-max_quarters:]
    quarterly_points: list[QuarterlyFinancialPoint] = []

    for end_str in sorted_ends:
        anchor_fact: _ParsedFact | None = None
        for metric in anchor_metrics:
            if end_str in flow_by_metric[metric]:
                anchor_fact = flow_by_metric[metric][end_str]
                break
        if anchor_fact is None:
            continue

        end_dt = anchor_fact.end_date
        latest_filed = anchor_fact.filed
        latest_accn = anchor_fact.accn
        form = anchor_fact.form
        fiscal_period = anchor_fact.fp
        fiscal_year = _fiscal_year_from_end_date(end_dt)

        def _get_q(name: str) -> float | None:
            nonlocal latest_filed, latest_accn
            fact = flow_by_metric[name].get(end_str)
            if fact is None:
                return None
            if fact.filed > latest_filed:
                latest_filed = fact.filed
                latest_accn = fact.accn
            return fact.val

        revenue = _get_q("revenue")
        gross_profit = _get_q("gross_profit")
        cost_of_revenue = _get_q("cost_of_revenue")
        if gross_profit is None and revenue is not None and cost_of_revenue is not None:
            gross_profit = revenue - cost_of_revenue

        operating_income = _get_q("operating_income")
        net_income = _get_q("net_income")
        operating_cash_flow = _get_q("operating_cash_flow")
        capex = _get_q("capex")
        free_cash_flow = (
            operating_cash_flow - abs(capex)
            if operating_cash_flow is not None and capex is not None
            else None
        )

        cash_fact = _match_instant_fact(cash_instants, end_dt, QUARTERLY_FORMS, max_day_diff=15)
        equity_fact = _match_instant_fact(equity_instants, end_dt, QUARTERLY_FORMS, max_day_diff=15)
        total_debt, _ = _resolve_total_debt(debt_pools, end_dt, QUARTERLY_FORMS)

        shares_fact = shares_flow_by_end.get(end_str)
        if shares_fact is None:
            shares_fact = _match_instant_fact(
                shares_instants, end_dt, QUARTERLY_FORMS, max_day_diff=15
            )
        if shares_fact is None:
            shares_fact = _match_instant_fact(
                shares_instants, end_dt, QUARTERLY_FORMS, max_day_diff=45
            )

        diluted_shares_val = (
            shares_fact.val if shares_fact is not None and shares_fact.val > 0 else None
        )

        quarterly_points.append(
            QuarterlyFinancialPoint(
                period_end=end_str,
                filed=latest_filed,
                form=form,
                fiscal_year=fiscal_year,
                fiscal_period=fiscal_period,
                accession_no=latest_accn,
                revenue=revenue,
                gross_profit=gross_profit,
                operating_income=operating_income,
                net_income=net_income,
                operating_cash_flow=operating_cash_flow,
                capex=capex,
                free_cash_flow=free_cash_flow,
                cash_and_equivalents=cash_fact.val if cash_fact else None,
                total_debt=total_debt,
                stockholders_equity=equity_fact.val if equity_fact else None,
                diluted_shares=diluted_shares_val,
            )
        )

    quarterly_points.sort(key=lambda p: p.period_end)
    return quarterly_points[-max_quarters:]
