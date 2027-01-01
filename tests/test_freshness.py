"""Rollover and outage regressions use saved source text, never live requests."""

from copy import deepcopy
from datetime import date
from pathlib import Path
from unittest import TestCase, mock
from urllib.error import URLError

from scripts import update_fuel_data as pipeline
from scripts.fetch_sources import discover_latest_cef_release
from scripts.fuel_calendar import current_adjustment_date, next_adjustment_date
from scripts.parse_forecast_data import parse_cef_daily_pdf
from scripts.sources import cef
from scripts.sources.base import AdapterResult


FIXTURES = Path("data/fixtures")
MONTHLY = FIXTURES / "cef-press-release-december-2026.txt"
DAILY = FIXTURES / "cef-daily-02-12-2026.txt"
BASELINE = {
    "petrol_95": {"coastal_cents_per_litre": 2937, "inland_cents_per_litre": 3024, "effective_date": "2026-11-04"},
    "diesel_50ppm": {"coastal_cents_per_litre": 3073, "inland_cents_per_litre": 3160, "effective_date": "2026-11-04"},
}


class FreshnessTests(TestCase):
    def test_adjustment_dates_before_on_and_after_rollover(self):
        for today, current, following in (
            (date(2026, 12, 1), "2026-11-04", "2026-12-02"),
            (date(2026, 12, 2), "2026-12-02", "2027-01-06"),
            (date(2027, 1, 1), "2026-12-02", "2027-01-06"),
            (date(2027, 1, 6), "2027-01-06", "2027-02-03"),
        ):
            with self.subTest(today=today):
                self.assertEqual(current_adjustment_date(today).isoformat(), current)
                self.assertEqual(next_adjustment_date(today), following)

    def test_monthly_fallback_and_repeat_do_not_double_apply(self):
        result = cef.parse_monthly_prices(MONTHLY, "https://cefgroup.co.za/release.pdf", BASELINE)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.payload["prices"]["petrol_95"]["inland_cents_per_litre"], 2672)
        self.assertEqual(result.payload["prices"]["diesel_50ppm"]["inland_cents_per_litre"], 3066)
        repeated = cef.parse_monthly_prices(MONTHLY, "https://cefgroup.co.za/release.pdf", result.payload["prices"])
        self.assertEqual(repeated.payload["prices"], result.payload["prices"])

    def test_monthly_fallback_cannot_skip_or_invent_a_baseline(self):
        for baseline in ({}, {fuel: dict(values, effective_date="2026-10-07") for fuel, values in BASELINE.items()}):
            with self.subTest(baseline=baseline):
                self.assertFalse(cef.parse_monthly_prices(MONTHLY, "fixture", baseline).ok)

    def test_current_report_preserves_review_period_and_price_basis(self):
        with mock.patch("scripts.parse_forecast_data._extract_pdf_text", return_value=DAILY.read_text()):
            parsed = parse_cef_daily_pdf(Path("Daily-02-12-2026.pdf"), "fixture")
        self.assertEqual(parsed.review_period_start, "2026-11-27")
        self.assertEqual(parsed.review_period_end, "2026-12-02")
        self.assertEqual(parsed.prices_effective_date, "2026-12-02")
        self.assertEqual(parsed.inland_prices, {"petrol_95": 2672, "diesel_50ppm": 3066})

    def test_large_recovery_with_thousands_separator_is_not_truncated(self):
        text = DAILY.read_text().replace("393.749", "10,393.749")
        with mock.patch("scripts.parse_forecast_data._extract_pdf_text", return_value=text):
            parsed = parse_cef_daily_pdf(Path("Daily-02-12-2026.pdf"), "fixture")
        self.assertEqual(parsed.petrol_95_estimated_change_cents, -10394)

    def test_fresh_download_cannot_refresh_old_review_period(self):
        forecast = {
            "as_of_date": "2026-12-03",
            "review_period_start": "2026-10-30",
            "review_period_end": "2026-12-03",
            "prices_effective_date": "2026-12-02",
            "petrol_95_estimated_change_cents": -407,
        }
        self.assertIsNone(pipeline._merge_forecast(forecast, None, date(2026, 12, 4))["as_of_date"])
        forecast["review_period_start"] = "2026-11-27"
        self.assertEqual(pipeline._merge_forecast(forecast, None, date(2026, 12, 4)), forecast)
        self.assertIsNone(pipeline._merge_forecast(forecast, None, date(2026, 12, 7))["as_of_date"])
        self.assertIsNone(pipeline._merge_forecast(forecast, None, date(2026, 12, 2))["as_of_date"])

    def test_pipeline_uses_monthly_fallback_and_checks_daily_prices(self):
        previous = {"prices": deepcopy(BASELINE), "sources": {"official_prices_url": "https://dmpr.example/schedule.zip"}}
        official = AdapterResult(ok=True, payload={"effective_date": "2026-11-04", "prices": deepcopy(BASELINE)}, source_url="https://dmpr.example/schedule.zip")
        def saved_download(url, bucket):
            return MONTHLY if bucket == "CEF monthly prices" else Path("Daily-02-12-2026.pdf")
        with (
            mock.patch.dict("os.environ", {"OFFICIAL_PRICES_URL": "", "FORECAST_URL": "", "SECONDARY_VALIDATION_URL": ""}),
            mock.patch.object(pipeline, "today_sast", return_value=date(2026, 12, 4)),
            mock.patch.object(pipeline, "_resolve_source_url", return_value="https://example.test/source"),
            mock.patch.object(pipeline, "_download_required", side_effect=saved_download),
            mock.patch.object(pipeline.dmre, "parse", return_value=official),
            mock.patch.object(pipeline, "discover_latest_cef_release", return_value="https://cefgroup.co.za/release.pdf"),
            mock.patch("scripts.parse_forecast_data._extract_pdf_text", return_value=DAILY.read_text()),
        ):
            dataset, _ = pipeline.build_dataset(previous)
            self.assertEqual(dataset["prices"]["petrol_95"]["inland_cents_per_litre"], 2672)
            self.assertEqual(dataset["next_adjustment_date"], "2027-01-06")
            self.assertEqual(dataset["forecast"]["as_of_date"], "2026-12-02")
            # A fresh run after the same source has aged must remove timing advice.
            with mock.patch.object(pipeline, "today_sast", return_value=date(2026, 12, 5)):
                stale, _ = pipeline.build_dataset(previous)
            self.assertIsNone(stale["recommendation"]["petrol_95"]["change_cents_per_litre"])
            changed = DAILY.read_text().replace("2,672.000", "2,772.000")
            with mock.patch("scripts.parse_forecast_data._extract_pdf_text", return_value=changed):
                with self.assertRaisesRegex(RuntimeError, "disagree"):
                    pipeline.build_dataset(previous)

    def test_monthly_discovery_ignores_future_announcements_and_handles_january(self):
        index = '<a href="https://cefgroup.co.za/2027-3/">2027</a><a href="https://cefgroup.co.za/2026-3/">2026</a>'
        future = '<a href="https://cefgroup.co.za/Press-Release-Change-06-January-2027.pdf">Future</a>'
        current = '<a href="https://cefgroup.co.za/Press-Release-Change-02-December-2026.pdf">Current</a>'
        with mock.patch("scripts.fetch_sources.fetch_text", side_effect=[(index, "index"), (future, "2027"), (current, "2026")]):
            self.assertIn("02-December-2026", discover_latest_cef_release(date(2027, 1, 1)))


    def test_monthly_rollover_unavailable_new_year_uses_effective_prior_release(self):
        index = '<a href="https://cefgroup.co.za/2031-3/">2031</a><a href="https://cefgroup.co.za/2030-3/">2030</a>'
        current = '<a href="https://cefgroup.co.za/Press-Release-Change-04-December-2030.pdf">Current</a>'
        with mock.patch("scripts.fetch_sources.fetch_text", side_effect=[(index, "index"), URLError("404"), (current, "2030")]):
            self.assertIn("04-December-2030", discover_latest_cef_release(date(2031, 1, 1)))
