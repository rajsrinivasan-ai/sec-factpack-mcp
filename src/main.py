"""Dual-mode entrypoint for sec-factpack-mcp (Apify Standby / Railway Server & Batch Actor).

Standby / Server mode is activated when ANY of the following holds:
  1. ``APIFY_META_ORIGIN == "STANDBY"``
  2. ``FACTPACK_SERVER_MODE == "true"``
  3. Running outside Apify (``not Actor.is_at_home()``), ``PORT`` is set,
     and ``FACTPACK_BATCH_MODE`` is not ``"true"``.

Otherwise runs in Apify Batch Actor mode, reading Actor input via
``Actor.get_input()`` and pushing results via ``Actor.push_data()``.

Strict billing invariant:
``charge_event`` is ONLY called AFTER ``FactPackService`` succeeds and returns
non-empty valid data. Errors and empty results are NEVER billed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import uvicorn
from apify import Actor
from pydantic import ValidationError

from src.billing import charge_event, is_ppe_enabled
from src.mcp_server import (
    create_asgi_app,
    is_valid_claim_report,
    is_valid_company_comparison,
    is_valid_fact_pack,
    is_valid_filing_list,
    is_valid_filing_section,
    parse_falsifiable_claims,
    validate_fact_pack_params,
    validate_tickers_list,
)
from src.sec_client import SecEdgarError, TickerNotFoundError
from src.service import FactPackService
from src.xbrl_parser import validate_as_of

logger = logging.getLogger(__name__)

VALID_BATCH_MODES = frozenset(
    {
        "fact_pack",
        "verify_claims",
        "filing_section",
        "list_filings",
        "compare_companies",
    }
)


def is_server_mode() -> bool:
    """Determine whether to boot the HTTP/MCP server or run a Batch Actor job."""
    if os.environ.get("APIFY_META_ORIGIN", "").strip().upper() == "STANDBY":
        return True
    if os.environ.get("FACTPACK_SERVER_MODE", "").strip().lower() == "true":
        return True
    if (
        not Actor.is_at_home()
        and bool(os.environ.get("PORT", "").strip())
        and os.environ.get("FACTPACK_BATCH_MODE", "").strip().lower() != "true"
    ):
        return True
    return False


def get_server_port() -> int:
    """Resolve bind port from Apify Standby or Railway environment variables."""
    raw_port = os.environ.get("APIFY_CONTAINER_PORT") or os.environ.get("PORT") or "3000"
    return int(raw_port)


def _normalize_batch_tickers(actor_input: dict[str, Any]) -> list[str]:
    """Accept either ``tickers: [...]`` or fallback ``ticker: 'AAPL'`` in batch input."""
    raw_tickers = actor_input.get("tickers")
    if raw_tickers is None and actor_input.get("ticker"):
        raw_tickers = [actor_input["ticker"]]
    if isinstance(raw_tickers, str):
        raw_tickers = [t.strip() for t in raw_tickers.split(",") if t.strip()]
    return validate_tickers_list(raw_tickers or [])


async def run_server(service: FactPackService | None = None) -> None:
    """Run the Starlette + FastMCP Streamable HTTP ASGI server with uvicorn."""
    port = get_server_port()
    log_level = os.environ.get("LOG_LEVEL", "info").strip().lower()
    app = create_asgi_app(service=service)
    logger.info("Starting sec-factpack-mcp server on 0.0.0.0:%d", port)
    config = uvicorn.Config(
        app=app,
        host="0.0.0.0",
        port=port,
        log_level=log_level,
    )
    server = uvicorn.Server(config)
    await server.serve()


async def run_batch(service: FactPackService | None = None) -> list[dict[str, Any]]:
    """Execute one Apify Batch Actor run from Actor input and push dataset items."""
    actor_input: dict[str, Any] = await Actor.get_input() or {}
    mode = str(actor_input.get("mode") or "fact_pack").strip().lower()
    if mode not in VALID_BATCH_MODES:
        msg = f"Invalid mode {mode!r}. Expected one of {sorted(VALID_BATCH_MODES)}."
        logger.error(msg)
        await Actor.fail(status_message=msg)
        return []

    try:
        tickers = _normalize_batch_tickers(actor_input)
    except ValueError as exc:
        msg = f"Invalid batch input tickers: {exc}"
        logger.error(msg)
        await Actor.fail(status_message=msg)
        return []

    raw_as_of = actor_input.get("as_of")
    try:
        as_of: str | None = (
            None if (raw_as_of is None or raw_as_of == "") else validate_as_of(raw_as_of)
        )
    except ValueError as exc:
        msg = f"Invalid batch input as_of: {exc}"
        logger.error(msg)
        await Actor.fail(status_message=msg)
        return []
    owns_service = service is None
    svc = service if service is not None else FactPackService()
    pushed_items: list[dict[str, Any]] = []

    try:
        if mode == "compare_companies":
            try:
                validated_tickers = validate_tickers_list(tickers, max_count=5)
                result = await svc.compare_companies(tickers=validated_tickers, as_of=as_of)
                if not is_valid_company_comparison(result):
                    raise ValueError(f"Empty comparison result for tickers {tickers}")
                await charge_event("company-compare", count=1)
                await Actor.push_data(result)
                pushed_items.append(result)
            except (TickerNotFoundError, SecEdgarError, ValueError, ValidationError) as exc:
                logger.warning("compare_companies failed without charging: %s", exc)
                err_item = {
                    "mode": mode,
                    "tickers": tickers,
                    "error": str(exc),
                    "charged": False,
                }
                await Actor.push_data(err_item)
                pushed_items.append(err_item)
            return pushed_items

        if mode == "fact_pack":
            share_price_raw = actor_input.get("share_price")
            share_prices_map = actor_input.get("share_prices")
            wacc_raw = actor_input.get("wacc")
            tg_raw = actor_input.get("terminal_growth")
            try:
                wacc = 0.10 if wacc_raw is None else float(wacc_raw)
                terminal_growth = 0.025 if tg_raw is None else float(tg_raw)
            except (TypeError, ValueError) as exc:
                msg = f"Invalid wacc or terminal_growth: {exc}"
                logger.error(msg)
                await Actor.fail(status_message=msg)
                return []

            for ticker in tickers:
                try:
                    sp: float | None = None
                    if isinstance(share_prices_map, dict) and ticker in share_prices_map:
                        sp = float(share_prices_map[ticker])
                    elif share_price_raw is not None and len(tickers) == 1:
                        sp = float(share_price_raw)
                    elif share_price_raw is not None and not isinstance(share_prices_map, dict):
                        sp = float(share_price_raw)

                    clean_ticker = validate_fact_pack_params(
                        ticker=ticker,
                        share_price=sp,
                        wacc=wacc,
                        terminal_growth=terminal_growth,
                    )
                    pack = await svc.get_company_fact_pack(
                        ticker=clean_ticker,
                        as_of=as_of,
                        share_price=sp,
                        wacc=wacc,
                        terminal_growth=terminal_growth,
                    )
                    if not is_valid_fact_pack(pack):
                        raise ValueError(f"Empty Fact Pack returned for {clean_ticker}")

                    await charge_event("fact-pack", count=1)
                    payload = pack.model_dump(mode="json")
                    await Actor.push_data(payload)
                    pushed_items.append(payload)
                except (TickerNotFoundError, SecEdgarError, ValueError, ValidationError) as exc:
                    logger.warning("fact_pack failed for %s without charging: %s", ticker, exc)
                    err_item = {
                        "mode": mode,
                        "ticker": ticker,
                        "error": str(exc),
                        "charged": False,
                    }
                    await Actor.push_data(err_item)
                    pushed_items.append(err_item)

        elif mode == "verify_claims":
            try:
                parsed_claims = parse_falsifiable_claims(actor_input.get("claims"))
            except (ValueError, ValidationError) as exc:
                msg = f"Invalid claims payload: {exc}"
                logger.error(msg)
                await Actor.fail(status_message=msg)
                return []

            for ticker in tickers:
                try:
                    report = await svc.verify_falsifiable_claims(
                        ticker=ticker,
                        claims=parsed_claims,
                        as_of=as_of,
                    )
                    if not is_valid_claim_report(report):
                        raise ValueError(f"No claim verification results for {ticker}")

                    await charge_event("claim-verify", count=1)
                    payload = report.model_dump(mode="json")
                    await Actor.push_data(payload)
                    pushed_items.append(payload)
                except (TickerNotFoundError, SecEdgarError, ValueError, ValidationError) as exc:
                    logger.warning("verify_claims failed for %s without charging: %s", ticker, exc)
                    err_item = {
                        "mode": mode,
                        "ticker": ticker,
                        "error": str(exc),
                        "charged": False,
                    }
                    await Actor.push_data(err_item)
                    pushed_items.append(err_item)

        elif mode == "filing_section":
            form = str(actor_input.get("form") or "10-K").strip()
            section = str(actor_input.get("section") or "1A").strip()
            max_chars_raw = actor_input.get("max_chars")
            try:
                max_chars = 25000 if max_chars_raw is None else int(max_chars_raw)
            except (TypeError, ValueError) as exc:
                msg = f"Invalid max_chars: {exc}"
                logger.error(msg)
                await Actor.fail(status_message=msg)
                return []

            for ticker in tickers:
                try:
                    if max_chars < 100:
                        raise ValueError("max_chars must be at least 100")
                    result = await svc.get_filing_section(
                        ticker=ticker,
                        form=form,
                        section=section,
                        max_chars=max_chars,
                        as_of=as_of,
                    )
                    if not is_valid_filing_section(result):
                        raise ValueError(
                            f"Empty filing section returned for {ticker} {form} Item {section}"
                        )

                    await charge_event("filing-section", count=1)
                    payload = result.model_dump(mode="json")
                    await Actor.push_data(payload)
                    pushed_items.append(payload)
                except (TickerNotFoundError, SecEdgarError, ValueError, ValidationError) as exc:
                    logger.warning("filing_section failed for %s without charging: %s", ticker, exc)
                    err_item = {
                        "mode": mode,
                        "ticker": ticker,
                        "form": form,
                        "section": section,
                        "error": str(exc),
                        "charged": False,
                    }
                    await Actor.push_data(err_item)
                    pushed_items.append(err_item)

        elif mode == "list_filings":
            forms = actor_input.get("forms")
            limit_raw = actor_input.get("limit")
            try:
                limit = 10 if limit_raw is None else int(limit_raw)
            except (TypeError, ValueError) as exc:
                msg = f"Invalid limit: {exc}"
                logger.error(msg)
                await Actor.fail(status_message=msg)
                return []

            for ticker in tickers:
                try:
                    if limit < 1:
                        raise ValueError("limit must be at least 1")
                    result = await svc.list_recent_filings(
                        ticker=ticker,
                        forms=forms,
                        limit=limit,
                        as_of=as_of,
                    )
                    if not is_valid_filing_list(result):
                        raise ValueError(f"No SEC filings found for {ticker}")

                    await charge_event("filing-list", count=1)
                    await Actor.push_data(result)
                    pushed_items.append(result)
                except (TickerNotFoundError, SecEdgarError, ValueError, ValidationError) as exc:
                    logger.warning("list_filings failed for %s without charging: %s", ticker, exc)
                    err_item = {
                        "mode": mode,
                        "ticker": ticker,
                        "error": str(exc),
                        "charged": False,
                    }
                    await Actor.push_data(err_item)
                    pushed_items.append(err_item)
    finally:
        if owns_service:
            await svc.aclose()

    return pushed_items


async def main() -> None:
    """Primary async entrypoint for Standby/Railway server or Apify Batch execution."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if is_server_mode():
        needs_actor_ctx = (
            os.environ.get("APIFY_META_ORIGIN", "").strip().upper() == "STANDBY"
            or is_ppe_enabled()
        )
        if needs_actor_ctx:
            async with Actor:
                await run_server()
        else:
            await run_server()
    else:
        async with Actor:
            await run_batch()


if __name__ == "__main__":
    asyncio.run(main())
