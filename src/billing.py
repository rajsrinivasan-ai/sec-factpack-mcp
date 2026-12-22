"""Apify Pay-Per-Event (PPE) billing wrapper for sec-factpack-mcp.

Safety invariant: callers MUST invoke ``charge_event`` ONLY after the underlying
SEC EDGAR / FactPackService call succeeds and returns non-empty, valid data.
Errors (TickerNotFoundError, SecEdgarError, ValueError) and empty outputs must
never be charged.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from apify import Actor

logger = logging.getLogger(__name__)

EVENT_PRICES_USD: dict[str, float] = {
    "fact-pack": 0.05,
    "claim-verify": 0.02,
    "filing-section": 0.03,
    "filing-list": 0.005,
    "company-compare": 0.08,
}


def is_ppe_enabled() -> bool:
    """Return True when running on Apify platform or with PPE test mode enabled."""
    return (
        bool(Actor.is_at_home())
        or os.environ.get("ACTOR_TEST_PAY_PER_EVENT", "").strip().lower() == "true"
    )


async def charge_event(
    event_name: str,
    count: int = 1,
    *,
    idempotency_key: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Charge an Apify Pay-Per-Event item when on Apify, or no-op in standalone mode.

    Args:
        event_name: Event identifier from ``EVENT_PRICES_USD``.
        count: Positive integer number of billable units (must be >= 1).
        idempotency_key: Optional deduplication key forwarded to ``Actor.charge``.
        request_id: Optional Standby request ID (e.g. from ``X-Actor-Request-ID``).

    Returns:
        Structured dictionary describing the billing action and unit pricing.
    """
    if event_name not in EVENT_PRICES_USD:
        raise ValueError(
            f"Unknown billable event {event_name!r}. "
            f"Valid events: {sorted(EVENT_PRICES_USD)}"
        )
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"count must be an integer >= 1, got {count!r}")

    unit_price = EVENT_PRICES_USD[event_name]

    if is_ppe_enabled():
        charge_kwargs: dict[str, Any] = {"event_name": event_name, "count": count}
        if idempotency_key is not None:
            charge_kwargs["idempotency_key"] = idempotency_key
        if request_id is not None:
            charge_kwargs["request_id"] = request_id

        result = await Actor.charge(**charge_kwargs)
        charged_count = int(getattr(result, "charged_count", count))
        limit_reached = bool(getattr(result, "event_charge_limit_reached", False))

        logger.info(
            "Charged PPE event=%s count=%d charged_count=%d limit_reached=%s",
            event_name,
            count,
            charged_count,
            limit_reached,
        )
        return {
            "charged": charged_count > 0,
            "mode": "apify_ppe",
            "event_name": event_name,
            "count": count,
            "charged_count": charged_count,
            "unit_price_usd": unit_price,
            "total_usd": round(unit_price * charged_count, 6),
            "event_charge_limit_reached": limit_reached,
        }

    return {
        "charged": False,
        "mode": "standalone",
        "event_name": event_name,
        "count": count,
        "unit_price_usd": unit_price,
    }
