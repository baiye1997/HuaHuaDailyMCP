"""Fail-closed current estimate frame contract shared by MCP consumers."""

from __future__ import annotations

import math
import re


_PERCENT_VALUE_PATTERN = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$", re.IGNORECASE)


def _parse_percent(value) -> float:
    if isinstance(value, bool) or value is None:
        return float("nan")
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if math.isfinite(parsed) else float("nan")
    if not isinstance(value, str):
        return float("nan")
    normalized = value.strip()
    if normalized.endswith("%"):
        normalized = normalized[:-1].strip()
    if not normalized or not _PERCENT_VALUE_PATTERN.fullmatch(normalized):
        return float("nan")
    parsed = float(normalized)
    return parsed if math.isfinite(parsed) else float("nan")


CURRENT_ESTIMATE_SOURCES = frozenset({
    "estimate",
    "estimate_official_confirmation",
    "exchange_close",
    "gold_spot",
    "huahua",
    "huahua_bond",
    "huahua_estimate",
    "huahua_stock",
    "index_direct_estimate",
    "market_factor_proxy_estimate",
    "official_overseas_est",
    "official_published",
    "p6_b",
    "p6_c",
    "p6_external_a",
    "p6_external_b",
    "qdii_market_proxy_estimate",
    "realtime",
    "reference_direct_estimate",
    "sector_proxy_estimate",
    "sina_official_current",
    "special_silver",
})


def _finite_number(value) -> float:
    if isinstance(value, bool):
        return float("nan")
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _clock_minutes(value) -> int | None:
    match = re.search(r"(?:^|\s|T)(\d{2}):(\d{2})", str(value or ""))
    if not match:
        return None
    hours, minutes = map(int, match.groups())
    return hours * 60 + minutes if hours <= 23 and minutes <= 59 else None


def is_verified_last_good_frame(item: dict) -> bool:
    """Match the App's structural checks; serving age belongs to the backend."""
    decision = item.get("estimateDecision")
    decision = decision if isinstance(decision, dict) else {}
    source = str(item.get("source") or "").strip().lower()
    display_date = str(item.get("display_date") or item.get("displayDate") or "")[:10]
    captured_at = str(item.get("lastGoodCapturedAt") or "")
    quote_minutes = _clock_minutes(item.get("gztime") or item.get("estimateTime"))
    close_clock = item.get("mktCloseClock")
    close_minutes = _clock_minutes("15:00" if close_clock is None else close_clock)
    previous_nav = _finite_number(item.get("prev_dwjz") or item.get("prevNav"))
    estimated_nav = _finite_number(item.get("estimatedNav") or item.get("nav"))
    change = item.get("estimatedChangePercent")
    if change is None:
        change = item.get("gszzl")
    return bool(
        source in CURRENT_ESTIMATE_SOURCES and source != "official_published"
        and item.get("stale") is True and item.get("freshness") == "stale"
        and item.get("fallbackReason") == "last_good_after_estimate_miss"
        and decision.get("status") == "partial"
        and math.isfinite(previous_nav) and previous_nav > 0
        and math.isfinite(estimated_nav) and estimated_nav > 0
        and math.isfinite(_parse_percent(change))
        and display_date and captured_at[:10] == display_date
        and _clock_minutes(captured_at) is not None
        and quote_minutes is not None and close_minutes is not None
        and quote_minutes <= close_minutes
    )


def estimate_frame_available(item: dict) -> bool:
    if not isinstance(item, dict) or not item:
        return False
    source = str(item.get("source") or "").strip().lower()
    if source not in CURRENT_ESTIMATE_SOURCES:
        return False
    decision = item.get("estimateDecision")
    decision_status = (
        str(decision.get("status") or "").strip().lower()
        if isinstance(decision, dict)
        else ""
    )
    freshness = str(
        item.get("freshness") or item.get("estimateFreshness") or ""
    ).strip().lower()
    if (
        decision_status == "unavailable"
        or (source != "official_published" and (
            item.get("stale") is True
            or item.get("estimateStale") is True
            or freshness == "stale"
        ) and not is_verified_last_good_frame(item))
    ):
        return False

    previous_nav = _finite_number(item.get("prev_dwjz") or item.get("prevNav"))
    estimated_nav = _finite_number(item.get("estimatedNav") or item.get("nav"))
    change_percent = item.get("estimatedChangePercent")
    if change_percent is None:
        change_percent = item.get("gszzl")
    parsed_change_percent = _parse_percent(change_percent)
    return (
        math.isfinite(previous_nav)
        and previous_nav > 0
        and (
            (math.isfinite(estimated_nav) and estimated_nav > 0)
            or math.isfinite(parsed_change_percent)
        )
    )
