"""CEF adapter — forecast from the latest daily Basic Fuel Price PDF."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from scripts.parse_forecast_data import parse_forecast
from scripts.sources.base import AdapterResult
from scripts.parse_official_prices import (
    apply_adjustments_to_prices,
    extract_text,
    parse_price_adjustments_text,
)
from scripts.fuel_calendar import current_adjustment_date


def parse_monthly_prices(path: Path, source_url: str, baseline: dict) -> AdapterResult:
    """Apply an official monthly change once to a verified, adjacent price schedule."""
    try:
        text, _ = extract_text(path)
        adjustments = parse_price_adjustments_text(text)
        effective = date.fromisoformat(adjustments.effective_date or "")
        prior_cycle = current_adjustment_date(effective - timedelta(days=1)).isoformat()
        if len({baseline.get(fuel, {}).get("effective_date") for fuel in ("petrol_95", "diesel_50ppm")}) != 1:
            raise ValueError("CEF monthly changes require both fuels from the same price schedule")
        for fuel in ("petrol_95", "diesel_50ppm"):
            if fuel not in adjustments.changes:
                raise ValueError(f"CEF announcement is missing {fuel} adjustment")
            if baseline.get(fuel, {}).get("effective_date") not in {prior_cycle, effective.isoformat()}:
                raise ValueError("CEF monthly changes require a verified current or preceding schedule")
        return AdapterResult(
            ok=True,
            payload={
                "effective_date": effective.isoformat(),
                "prices": apply_adjustments_to_prices(baseline, adjustments),
                "adjustments": adjustments.changes,
            },
            source_url=source_url,
            path=path,
        )
    except Exception as exc:
        return AdapterResult(ok=False, payload=None, error=str(exc), source_url=source_url, path=path)


def parse(path: Path, source_url: str) -> AdapterResult:
    try:
        parsed = parse_forecast(path, source_url)
        return AdapterResult(
            ok=True,
            payload={
                "as_of_date": parsed.as_of_date,
                "petrol_95_estimated_change_cents": parsed.petrol_95_estimated_change_cents,
                "diesel_50ppm_estimated_change_cents": parsed.diesel_50ppm_estimated_change_cents,
                "direction": parsed.direction,
                "diesel_50ppm_direction": parsed.diesel_50ppm_direction,
                "confidence": parsed.confidence,
                "source_url": parsed.source_url,
                "review_period_start": parsed.review_period_start,
                "review_period_end": parsed.review_period_end,
                "prices_effective_date": parsed.prices_effective_date,
                "inland_prices": parsed.inland_prices,
            },
            source_url=source_url,
            path=path,
        )
    except Exception as exc:
        return AdapterResult(ok=False, payload=None, error=str(exc), source_url=source_url, path=path)
