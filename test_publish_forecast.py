import json
import os
import tempfile
import unittest
from contextlib import ExitStack, chdir
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

import publish_forecast as p


class ProviderRecoveryTest(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        stack.enter_context(chdir(stack.enter_context(tempfile.TemporaryDirectory())))
        stack.enter_context(patch.dict(os.environ, SALA_ENABLE_MET_NORWAY="true", SALA_RETRY_RUN="false"))
        self.now = datetime(2026, 12, 10, 23, 8, tzinfo=p.BANGKOK)
        clock = stack.enter_context(patch.object(p, "datetime", wraps=datetime))
        clock.now.side_effect = lambda tz: self.now.astimezone(tz)
        self.http = stack.enter_context(patch.object(p, "urlopen"))
        self.output = Path("public/weather.json")

    def times(self):
        start = self.now.replace(minute=0)
        return [start + timedelta(hours=i) for i in range(49)]

    def primary(self):
        raw = {"hourly": {"time": [int(t.timestamp()) for t in self.times()],
                          "weather_code": [2]*49, "temperature_2m": [28.2]*49,
                          "apparent_temperature": [31.1]*49, "visibility": [12000]*49,
                          "rain": [0.1]*49, "showers": [0.0]*49}, "daily": p.solar_schedule(self.now)}
        return BytesIO(json.dumps(raw).encode())

    def test_short_primary_does_not_erase_rain(self):
        raw = json.load(self.primary())
        raw["hourly"]["rain"].pop()
        self.http.side_effect = [BytesIO(json.dumps(raw).encode()), self.met("rain")]
        p.main()
        feed = json.loads(self.output.read_text())
        self.assertEqual(feed["source"], "MET Norway")
        self.assertEqual(feed["hourly"]["rain_mm"], [0.1]*48)

    def test_primary_accepts_zero_rain_but_rejects_missing_series(self):
        raw = json.load(self.primary())
        raw["hourly"]["rain"] = [0]*49
        self.assertEqual(p.open_meteo_forecast(raw, self.now)["hourly"]["rain_mm"], [0]*48)
        raw["hourly"]["visibility"] = [None]*49
        with self.assertRaises(ValueError):
            p.open_meteo_forecast(raw, self.now)

    @patch.object(p, "sleep")
    def test_pages_recovers_from_timeout_and_bad_gateway(self, sleep):
        self.http.side_effect = [TimeoutError(), HTTPError(p.PUBLIC_URL, 502, "", {}, None),
                                 BytesIO(b'{"ok":true}')]
        self.assertEqual(p.read_published(self.now), {"ok": True})
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 5])

    @patch.object(p, "sleep")
    def test_pages_respects_rate_limit(self, sleep):
        self.http.side_effect = self.limited(p.PUBLIC_URL, 3600)
        with self.assertRaises(HTTPError):
            p.read_published(self.now)
        sleep.assert_not_called()

    @patch.object(p, "sleep")
    def test_pages_outage_still_builds_valid_forecast(self, sleep):
        self.http.side_effect = [TimeoutError(), TimeoutError(),
                                 HTTPError(p.PUBLIC_URL, 503, "", {}, None), self.primary()]
        prior = Path("previous-weather.json")
        previous = p.read_previous(self.now)
        prior.write_text(json.dumps(previous))
        with patch.dict(os.environ, SALA_PREVIOUS_FEED=str(prior)):
            p.main()
        feed = json.loads(self.output.read_text())
        self.assertTrue(p.published_in_window(feed, self.now))
        self.assertEqual(feed["publication_reason"], "Live feed unavailable for comparison")
        self.assertEqual(self.http.call_count, 4)

    @patch.object(p, "sleep")
    def test_workflow_output_survives_pages_outage(self, sleep):
        self.http.side_effect = TimeoutError()
        with patch.dict(os.environ, SKIP_CURRENT="true", GITHUB_OUTPUT="outputs"):
            p.check_window()
        self.assertEqual(Path("outputs").read_text(), "current=false\n")
        previous = json.loads(Path("previous-weather.json").read_text())
        self.assertTrue(previous["comparison_unavailable"])
        self.assertEqual(self.http.call_count, 3)

    def test_workflow_skips_valid_current_feed(self):
        self.http.side_effect = [self.primary()]
        p.main()
        self.http.side_effect = [BytesIO(self.output.read_bytes())]
        with patch.dict(os.environ, SKIP_CURRENT="true", GITHUB_OUTPUT="outputs"):
            p.check_window()
        self.assertEqual(Path("outputs").read_text(), "current=true\n")

    def test_invalid_met_cache_does_not_block_next_retry(self):
        bad = self.met(None)
        bad.headers = {"Last-Modified": "Thu, 10 Dec 2026 15:00:00 GMT"}
        self.http.side_effect = [self.limited(p.FORECAST_URL, 10800), bad,
                                 self.limited(p.DWD_URL, 10800)]
        with self.assertRaises(RuntimeError):
            p.main()
        self.assertEqual(set(p.read_cache(p.MET_CACHE)), {"retry_at"})
        self.now += timedelta(hours=2, minutes=59)
        p.main()
        self.assertEqual(self.http.call_count, 3)
        self.now += timedelta(hours=1)
        self.http.side_effect = [self.limited(p.FORECAST_URL, 10800), self.met("cloudy")]
        p.main()
        request = self.http.call_args.args[0]
        self.assertNotIn("If-modified-since", request.headers)
        self.assertEqual(json.loads(self.output.read_text())["source"], "MET Norway")

    def test_primary_drops_unknown_daily_fields(self):
        raw = json.load(self.primary())
        raw["daily"]["unused"] = [float("nan")]
        result = p.open_meteo_forecast(raw, self.now)
        self.assertEqual(set(result["daily"]), {"time", "sunrise", "sunset"})
        json.dumps(result, allow_nan=False)

    def test_credit_separators_are_utf8(self):
        self.http.side_effect = [self.primary()]
        p.main()
        credits = Path("public/index.html").read_bytes() + (p.MET_CREDIT + p.DWD_CREDIT).encode()
        self.assertNotIn(bytes.fromhex("c382c2b7"), credits)
        self.assertEqual(credits.count(bytes.fromhex("c2b7")), 4)

    def test_future_feed_cannot_suppress_current_forecast(self):
        now = self.now
        self.now += timedelta(hours=1)
        future = dict(p.open_meteo_forecast(json.load(self.primary()), self.now),
                      source="Open-Meteo", published_at=int(self.now.timestamp()))
        current = dict(future, published_at=int(now.timestamp()))
        self.assertEqual(p.publication_reason(future, current), "Repair future-dated live feed")

    def test_publish_decision_across_midnight(self):
        def candidate():
            data = p.open_meteo_forecast(json.load(self.primary()), self.now)
            return dict(data, source="Open-Meteo", published_at=int(self.now.timestamp()))
        previous = candidate()
        self.now += timedelta(hours=1)
        new = candidate()
        self.assertEqual(p.publication_reason(previous, new), "")
        new["hourly"]["rain_mm"][5] += 0.1
        self.assertEqual(p.publication_reason(previous, new), "Forecast changed: hourly")
        self.assertEqual(p.publication_reason(previous, dict(new, source="MET Norway")), "Forecast provider changed")
        self.now += timedelta(hours=37)
        self.assertTrue(p.publication_reason(previous, candidate()).startswith("Coverage extended"))

    def test_scheduler_writes_an_artifact_only_for_changed_data(self):
        self.http.side_effect = [self.primary()]
        p.main()
        prior = Path("previous-weather.json")
        self.output.replace(prior)
        self.now += timedelta(hours=1)
        with patch.dict(os.environ, SALA_PREVIOUS_FEED=str(prior)):
            self.http.side_effect = [self.primary()]
            p.main()
            self.assertFalse(self.output.exists())
            revised = json.load(self.primary())
            revised["hourly"]["temperature_2m"][0] += 1
            self.http.side_effect = [BytesIO(json.dumps(revised).encode())]
            p.main()
        publication = json.loads(self.output.read_text())
        self.assertEqual(publication["publication_reason"], "Forecast changed: hourly")
        self.assertEqual(publication["published_at"], int(self.now.timestamp()))
        self.assertEqual(publication["source_fetched_at"], int(self.now.timestamp()))
        self.assertTrue(p.published_in_window(publication, self.now))

    def test_coverage_only_publication_retains_first_retrieval_time(self):
        self.http.side_effect = [self.primary()]
        p.main()
        prior = Path("previous-weather.json")
        self.output.replace(prior)
        first_receipt = int(self.now.timestamp())
        self.now += timedelta(hours=37)
        with patch.dict(os.environ, SALA_PREVIOUS_FEED=str(prior)):
            self.http.side_effect = [self.primary()]
            p.main()
        refreshed = json.loads(self.output.read_text())
        self.assertEqual(refreshed["publication_reason"], p.COVERAGE_EXTENDED)
        self.assertEqual(refreshed["source_fetched_at"], first_receipt)
        self.assertGreater(refreshed["published_at"], first_receipt)

    def met(self, symbol):
        rows = [{"time": t.isoformat(), "data": {
            "instant": {"details": {"air_temperature": 28.2, "apparent_air_temperature": 31.1}},
            "next_1_hours": {"summary": {"symbol_code": symbol}, "details": {"precipitation_amount": 0.1}},
        }} for t in self.times()]
        response = BytesIO(json.dumps({"properties": {"timeseries": rows}}).encode())
        response.headers = {}
        return response

    def dwd(self):
        steps = "".join(f"<d:TimeStep>{t.isoformat()}</d:TimeStep>" for t in self.times())
        fields = {"TTT": 301, "Td": 296, "FF": 1, "N": 50, "RR1c": 0.2, "VV": 12000}
        series = "".join(f'<d:Forecast d:elementName="{key}"><d:value>{(" "+str(value))*49}</d:value></d:Forecast>'
                         for key, value in fields.items())
        xml = (f'<kml xmlns="http://www.opengis.net/kml/2.2" '
               f'xmlns:d="https://opendata.dwd.de/weather/lib/pointforecast_dwd_extension_V1_0.xsd">'
               f'<d:IssueTime>{self.now.isoformat()}</d:IssueTime><d:ForecastTimeSteps>{steps}</d:ForecastTimeSteps>'
               f'<Placemark><name>48455</name>{series}</Placemark></kml>')
        result = BytesIO()
        with ZipFile(result, "w") as package:
            package.writestr("test_48455.kml", xml)
        result.seek(0)
        return result

    def limited(self, url, seconds):
        return HTTPError(url, 429, "Limited", {"Retry-After": str(seconds)}, None)

    def test_primary_limit_uses_met_and_reuses_its_cache(self):
        self.http.side_effect = [self.limited(p.FORECAST_URL, 7200), self.met("lightrain")]
        p.main()
        self.assertEqual(json.loads(self.output.read_text())["source"], "MET Norway")
        self.now += timedelta(hours=1)
        p.main()
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(len(json.loads(self.output.read_text())["hourly"]["time"]), 48)

    def test_malformed_met_falls_through_to_dwd(self):
        self.http.side_effect = [self.limited(p.FORECAST_URL, 7200), self.met(None), self.dwd()]
        p.main()
        feed = json.loads(self.output.read_text())
        self.assertEqual(feed["source"], "Deutscher Wetterdienst (DWD)")
        self.assertTrue(p.published_in_window(feed, self.now))

    def test_primary_and_secondary_resume_in_priority_order_after_limits(self):
        self.http.side_effect = [self.limited(p.FORECAST_URL, 21600),
                                 self.limited(p.MET_URL, 10800), self.dwd()]
        p.main()
        self.assertEqual(json.loads(self.output.read_text())["source"], "Deutscher Wetterdienst (DWD)")
        self.now += timedelta(hours=3)
        self.http.side_effect = [self.met("cloudy")]
        p.main()
        self.assertEqual(json.loads(self.output.read_text())["source"], "MET Norway")
        self.now += timedelta(hours=3)
        self.http.side_effect = [self.primary()]
        p.main()
        self.assertEqual(json.loads(self.output.read_text())["source"], "Open-Meteo")

    def test_three_limits_preserve_the_feed_and_primary_recovers(self):
        self.http.side_effect = [self.primary()]
        p.main()
        previous = self.output.read_bytes()
        self.now += timedelta(hours=1)
        self.http.side_effect = [self.limited(url, delay) for url, delay in (
            (p.FORECAST_URL, 10800), (p.MET_URL, 21600), (p.DWD_URL, 21600))]
        with self.assertRaisesRegex(RuntimeError, "All three"):
            p.main()
        failure_time = self.now.timestamp()
        self.assertEqual(p.retry_times()["DWD"], failure_time + 21600)
        self.assertEqual(json.loads(p.MET_CACHE.read_text())["retry_at"], failure_time + 21600)
        for _ in range(2):
            self.now += timedelta(hours=1)
            p.main()
        self.assertEqual(self.http.call_count, 4)
        self.assertEqual(self.output.read_bytes(), previous)
        self.now += timedelta(hours=1)
        self.http.side_effect = [self.primary()]
        p.main()
        feed = json.loads(self.output.read_text())
        self.assertEqual(feed["source"], "Open-Meteo")
        self.assertTrue(p.published_in_window(feed, self.now))

    def test_early_third_check_does_not_restart_three_hour_wait(self):
        self.http.side_effect = [self.limited(url, 10800)
                                 for url in (p.FORECAST_URL, p.MET_URL, p.DWD_URL)]
        with self.assertRaises(RuntimeError):
            p.main()
        self.now += timedelta(hours=2, minutes=59)
        p.main()
        self.assertEqual(self.http.call_count, 3)
        self.now += timedelta(hours=1, minutes=1)
        self.http.side_effect = [self.primary()]
        p.main()
        self.assertEqual(json.loads(self.output.read_text())["source"], "Open-Meteo")

    def test_broken_retry_cache_repairs_once_then_recovers(self):
        p.RETRY_FILE.parent.mkdir()
        p.RETRY_FILE.write_text("{")
        p.main()
        self.http.assert_not_called()
        self.now += timedelta(hours=3)
        self.http.side_effect = [self.primary()]
        p.main()
        self.assertTrue(p.published_in_window(json.loads(self.output.read_text()), self.now))


if __name__ == "__main__":
    unittest.main()
