"""Build and publish the app payload from live DMPR and CEF sources."""

from __future__ import annotations

import json
import os
import sys
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.calculate_recommendation import calculate_recommendation
from scripts.fetch_sources import (
    CEF_DAILY_INDEX_URL,
    discover_latest_cef_daily_pdf,
    discover_latest_cef_release,
    safe_download,
)
from scripts.publish_v1_api import publish_v1_api
from scripts.sources import aa, cef, dmre
from scripts.validate_data import validate_dataset
from scripts.fuel_calendar import current_adjustment_date, next_adjustment_date, today_sast


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_DIR = ROOT / "public"
RAW_DIR = ROOT / "data" / "raw"
SUPPORTED_FUELS = {"petrol_95", "diesel_50ppm"}


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def load_manual_override() -> dict:
    return load_json(ROOT / "data" / "manual-override.json", {"enabled": False, "reason": "", "prices": {}, "forecast": {}})


def _resolve_source_url(explicit: str, kind: str) -> str:
    """Use the current DMPR workbook for prices and CEF for forecasts."""

    if explicit:
        return explicit
    if kind == "forecast":
        return discover_latest_cef_daily_pdf(os.getenv("CEF_DAILY_INDEX_URL", CEF_DAILY_INDEX_URL))
    if kind == "official":
        return dmre.current_schedule_url()
    return ""


def _download_required(url: str, bucket: str) -> Path:
    download = safe_download(url, RAW_DIR)
    if download:
        return download.path
    raise RuntimeError(f"{bucket} download failed for url={url!r}; refusing to publish sample data")


def _merge_forecast(candidate: dict, previous: dict | None, today: date | None = None) -> dict:
    today = today or today_sast()
    effective = current_adjustment_date(today)
    # The new CEF review starts on the Friday before the monthly price change.
    review_start = effective - timedelta(days=(effective.weekday() - 4) % 7)
    for forecast in (candidate, (previous or {}).get("forecast", {})):
        try:
            as_of = date.fromisoformat(forecast["as_of_date"])
            start = date.fromisoformat(forecast["review_period_start"])
            end = date.fromisoformat(forecast["review_period_end"])
            price_date = date.fromisoformat(forecast["prices_effective_date"])
        except (KeyError, TypeError, ValueError):
            continue
        if (0 <= (today - as_of).days < 3 and review_start <= start <= end == as_of
                and price_date == effective):
            return deepcopy(forecast)
    return {
        "petrol_95_estimated_change_cents": None,
        "diesel_50ppm_estimated_change_cents": None,
        "direction": "unknown",
        "diesel_50ppm_direction": "unknown",
        "confidence": "unknown",
        "as_of_date": None,
    }


def _load_official_prices(previous: dict | None, today: date, logs: list[str]):
    expected = current_adjustment_date(today).isoformat()
    explicit = os.getenv("OFFICIAL_PRICES_URL", "")
    result = None
    try:
        url = _resolve_source_url(explicit, "official")
        path = _download_required(url, "official prices")
        result = dmre.parse(path, url, previous_prices=(previous or {}).get("prices"))
        if result.ok:
            for values in result.payload["prices"].values():
                values.setdefault("effective_date", result.payload["effective_date"])
            if result.payload["effective_date"] == expected:
                return result
        logs.append(f"DMPR schedule unavailable or not effective {expected}: {result.error or (result.payload or {}).get('effective_date')}")
    except Exception as exc:
        logs.append(f"DMPR schedule failed: {exc}")
    if explicit:
        raise RuntimeError("\n".join(logs))

    baselines = []
    if result and result.ok:
        baselines.append(result.payload["prices"])
    previous_url = ((previous or {}).get("sources") or {}).get("official_prices_url", "")
    if urlparse(previous_url).scheme in {"https", "http"}:
        baselines.append((previous or {}).get("prices", {}))
    baselines.sort(key=lambda prices: min((v.get("effective_date", "") for v in prices.values()), default=""), reverse=True)
    url = discover_latest_cef_release(today)
    path = _download_required(url, "CEF monthly prices")
    for baseline in baselines:
        fallback = cef.parse_monthly_prices(path, url, baseline)
        if fallback.ok and fallback.payload["effective_date"] == expected:
            logs.append("Using CEF monthly announcement with a verified price baseline")
            return fallback
    raise RuntimeError("\n".join(logs + [f"No verified official prices effective {expected}; keeping published data unchanged"]))


def _build_recommendations(dataset: dict) -> dict[str, dict]:
    recommendations: dict[str, dict] = {}
    for fuel_key, prices in dataset["prices"].items():
        if fuel_key not in SUPPORTED_FUELS:
            continue
        recommendations[fuel_key] = calculate_recommendation(
            fuel_key=fuel_key,
            current_prices=prices,
            forecast=dataset["forecast"],
            next_adjustment_date=dataset["next_adjustment_date"],
        )
    return recommendations


def build_dataset(previous: dict | None = None) -> tuple[dict, list[str]]:
    logs: list[str] = []
    today = today_sast()
    forecast_url_env = os.getenv("FORECAST_URL", "")
    secondary_url = os.getenv("SECONDARY_VALIDATION_URL", "")

    forecast_url = _resolve_source_url(forecast_url_env, "forecast")
    forecast_path = _download_required(forecast_url, "forecast")
    official_result = _load_official_prices(previous, today, logs)
    forecast_result = cef.parse(forecast_path, forecast_url or forecast_path.name)

    secondary_download = safe_download(secondary_url, RAW_DIR) if secondary_url else None
    secondary_result = aa.parse(secondary_download.path, secondary_download.url) if secondary_download else None

    if not official_result.ok:
        logs.append(f"official_prices failed: {official_result.error}")
        raise RuntimeError("\n".join(logs))

    if not forecast_result.ok:
        raise RuntimeError(f"CEF report failed: {forecast_result.error}; keeping published data unchanged")
    forecast_payload = forecast_result.payload
    if forecast_payload.get("prices_effective_date") != current_adjustment_date(today).isoformat():
        raise RuntimeError("CEF report does not confirm the current price schedule; keeping published data unchanged")
    for fuel in SUPPORTED_FUELS:
        official = official_result.payload["prices"][fuel]["inland_cents_per_litre"]
        reported = forecast_payload.get("inland_prices", {}).get(fuel)
        if reported is None or abs(official - reported) > 1:
            raise RuntimeError(f"{fuel}: official prices disagree with CEF daily prices ({official} vs {reported})")
    merged_forecast = _merge_forecast(forecast_payload, previous, today)
    forecast_available = merged_forecast.get("as_of_date") is not None
    if not forecast_available:
        logs.append("::warning::No recent forecast for the current review period; publishing prices without timing advice")

    adjustments = official_result.payload.get("adjustments") or {}
    dataset = {
        "schema_version": 1,
        "last_updated": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "status": "ok",
        "manual_override": False,
        "next_adjustment_date": next_adjustment_date(today),
        "source_status": {
            "official_prices": "ok" if official_result.ok else "error",
            "forecast": "ok" if forecast_available else "unavailable",
        },
        "prices": {
            fuel_key: prices
            for fuel_key, prices in official_result.payload["prices"].items()
            if fuel_key in SUPPORTED_FUELS
        },
        "adjustments": {
            fuel_key: int(value)
            for fuel_key, value in adjustments.items()
            if fuel_key in SUPPORTED_FUELS
        },
        "forecast": merged_forecast,
        "recommendation": {},
        "sources": {
            "official_prices_url": official_result.source_url,
            "forecast_url": forecast_result.source_url or "",
            "validation_url": secondary_result.source_url if secondary_result else "",
        },
    }
    for values in dataset["prices"].values():
        if not values.get("effective_date"):
            values["effective_date"] = official_result.payload["effective_date"]
    dataset["recommendation"] = _build_recommendations(dataset)
    return dataset, logs


def apply_manual_override(dataset: dict, override: dict) -> dict:
    if not override.get("enabled"):
        return dataset
    merged = deepcopy(dataset)
    if override.get("prices"):
        merged["prices"] = {
            fuel_key: prices
            for fuel_key, prices in override["prices"].items()
            if fuel_key in SUPPORTED_FUELS
        }
    if override.get("forecast"):
        merged["forecast"].update(override["forecast"])
    merged["manual_override"] = True
    merged["recommendation"] = _build_recommendations(merged)
    return merged


def main() -> int:
    fuel_data_path = PUBLIC_DIR / "fuel-data.json"
    history_path = PUBLIC_DIR / "fuel-data-history.json"
    previous = load_json(fuel_data_path, None)
    manual_override = load_manual_override()
    try:
        dataset, logs = build_dataset(previous)
        dataset = apply_manual_override(dataset, manual_override)
        errors = validate_dataset(dataset, previous)
        if errors:
            raise RuntimeError("\n".join(errors))

        # Compat path for older app builds; v1 is the public API.
        write_json(fuel_data_path, dataset)
        publish_info = publish_v1_api(PUBLIC_DIR, dataset)
        logs.append(
            "v1 api published months="
            + ",".join(publish_info["available_months"])
            + (f" removed={','.join(publish_info['removed_months'])}" if publish_info["removed_months"] else "")
        )

        # No infinite history — month packs under public/v1/months/ are the archive.
        if history_path.exists():
            history_path.unlink()

        for line in logs:
            print(line)
        return 0
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
