import gzip
import json
import os
from calendar import isleap
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from io import BytesIO
from math import acos, cos, degrees, exp, radians, sin, tau
from pathlib import Path
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

LATITUDE, LONGITUDE = 13.7563, 100.5018
BANGKOK = timezone(timedelta(hours=7))
FORECAST_URL = (
    f"https://api.open-meteo.com/v1/forecast?latitude={LATITUDE}&longitude={LONGITUDE}"
    "&hourly=weather_code,temperature_2m,apparent_temperature,visibility,rain,showers"
    "&daily=sunrise,sunset&forecast_days=3&forecast_hours=49"
    "&timezone=Asia%2FBangkok&timeformat=unixtime"
)
MET_URL = (
    "https://api.met.no/weatherapi/locationforecast/2.0/complete"
    f"?lat={LATITUDE}&lon={LONGITUDE}"
)
MET_CACHE = Path(".forecast-cache/met-norway.json")
RETRY_FILE = Path(".forecast-cache/retry-times.json")
DWD_URL = (
    "https://opendata.dwd.de/weather/local_forecasts/mos/MOSMIX_L/"
    "single_stations/48455/kml/MOSMIX_L_LATEST_48455.kmz"
)
PUBLIC_URL = "https://pob2527.github.io/sala-weather/weather.json"
COVERAGE_EXTENDED = "Coverage extended: forecasts agreed on overlapping times"
OPEN_METEO_CREDIT = '<a href="https://open-meteo.com/">Open-Meteo</a>'
MET_CREDIT = (
    '<a href="https://www.met.no/en">MET Norway</a> · '
    '<a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a> · '
    'Weather categories adapted for Sala. '
    '<a href="https://gml.noaa.gov/grad/solcalc/solareqns.PDF">Sun times calculated locally</a>.'
)
DWD_CREDIT = (
    '<a href="https://opendata.dwd.de/weather/local_forecasts/mos/">Deutscher Wetterdienst (DWD)</a> · '
    'Bangkok station 48455. Weather, feels-like and sunrise/sunset adapted for Sala.'
)


def forecast_payload(data, now):
    hourly = data["hourly"]
    times = hourly["time"]
    codes = hourly["weather_code"]
    if len(times) != 48 or len(codes) != 48:
        raise ValueError("Expected 48 hourly forecast entries")
    if any(type(t) is not int or t != times[0] + i * 3600 for i, t in enumerate(times)):
        raise ValueError("Forecast hours are not consecutive")
    current_hour = int(now.timestamp()) // 3600 * 3600
    if times[0] != current_hour:
        raise ValueError("Forecast must start at the current Bangkok hour")
    if any(type(code) is not int or code not in (0, 1, 2, 3, 45, 48)
           and not 51 <= code <= 99 for code in codes):
        raise ValueError("Invalid weather code")
    daily = data["daily"]
    dates = daily["time"]
    rises = daily["sunrise"]
    sets = daily["sunset"]
    if len(dates) != 3 or len(rises) != 3 or len(sets) != 3:
        raise ValueError("Expected three days of sunrise and sunset data")
    for i, (day, rise, sunset) in enumerate(zip(dates, rises, sets)):
        if any(type(value) is not int for value in (day, rise, sunset)):
            raise ValueError("Invalid solar timestamp")
        if day != dates[0] + i * 86400 or not day < rise < sunset < day + 86400:
            raise ValueError("Invalid Bangkok solar schedule")
    if int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()) != dates[0]:
        raise ValueError("Solar schedule does not start today in Bangkok")
    published_hourly = {"time": times, "weather_code": codes}
    for field in ("temperature_2m", "apparent_temperature"):
        temperatures = hourly[field]
        if len(temperatures) != len(times) or any(
            type(value) not in (int, float) or not -50 <= value <= 65 for value in temperatures
        ):
            raise ValueError(f"Missing or invalid {field}")
        published_hourly[field] = temperatures
    for field, maximum, digits in (("rain_mm", 500, 2), ("visibility_m", 1_000_000, None)):
        readings = hourly.get(field, ())
        if len(readings) != len(times):
            readings = [None] * len(times)
        published_hourly[field] = [
            round(value, digits) if type(value) in (int, float) and 0 <= value <= maximum else None
            for value in readings
        ]
    solar = {"time": dates, "sunrise": rises, "sunset": sets}
    return {"hourly": published_hourly, "daily": solar, "source_issued_at": data.get("source_issued_at")}


def open_meteo_forecast(data, now):
    readings = data["hourly"]
    # Require the final accumulation endpoint before accepting the primary feed.
    times = readings["time"]
    if (len(times) < 49 or type(times[48]) is not int or times[48] != times[47] + 3600
            or any(len(readings[field]) < 49 for field in ("rain", "showers"))
            or len(readings["visibility"]) < 48):
        raise ValueError("Incomplete Open-Meteo rain or visibility window")
    hourly = {
        field: readings[field][:48]
        for field in ("time", "weather_code", "temperature_2m", "apparent_temperature")
    }
    hourly["visibility_m"] = readings.get("visibility", ())[:48]
    # Each published row starts an hour. Rain and showers are stamped at the hour's end.
    hourly["rain_mm"] = [
        rain + showers if type(rain) in (int, float) and type(showers) in (int, float) else None
        for rain, showers in zip(readings.get("rain", ())[1:49], readings.get("showers", ())[1:49])
    ]
    payload = forecast_payload({"hourly": hourly, "daily": data["daily"]}, now)
    for field in ("rain_mm", "visibility_m"):
        if not any(value is not None for value in payload["hourly"][field]):
            raise ValueError(f"Open-Meteo supplied no usable {field}")
    return payload


def solar_schedule(now):
    # NOAA fractional-year equations, using Bangkok local noon for each date.
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    latitude = radians(LATITUDE)
    days, rises, sets = [], [], []
    for offset in range(3):
        day = midnight + timedelta(days=offset)
        year_angle = tau * (day.timetuple().tm_yday - 1) / (365 + isleap(day.year))
        equation = 229.18 * (
            0.000075 + 0.001868 * cos(year_angle) - 0.032077 * sin(year_angle)
            - 0.014615 * cos(2 * year_angle) - 0.040849 * sin(2 * year_angle)
        )
        declination = (
            0.006918 - 0.399912 * cos(year_angle) + 0.070257 * sin(year_angle)
            - 0.006758 * cos(2 * year_angle) + 0.000907 * sin(2 * year_angle)
            - 0.002697 * cos(3 * year_angle) + 0.00148 * sin(3 * year_angle)
        )
        hour_angle = acos(
            (cos(radians(90.833)) - sin(latitude) * sin(declination))
            / (cos(latitude) * cos(declination))
        )
        noon = 720 - 4 * LONGITUDE - equation + 7 * 60
        half_day = 4 * degrees(hour_angle)
        stamp = int(day.timestamp())
        days.append(stamp)
        rises.append(stamp + round(60 * (noon - half_day)))
        sets.append(stamp + round(60 * (noon + half_day)))
    return {"time": days, "sunrise": rises, "sunset": sets}


def met_weather_code(symbol):
    condition = symbol.split("_")[0]
    if any(word in condition for word in ("rain", "sleet", "snow", "thunder")):
        return 61
    return {"clearsky": 0, "fair": 1, "partlycloudy": 2, "cloudy": 3, "fog": 45}[condition]


def met_forecast(data, now):
    start = int(now.timestamp()) // 3600 * 3600
    hourly = {"time": [], "weather_code": [], "temperature_2m": [],
              "apparent_temperature": [], "rain_mm": []}
    for row in data["properties"]["timeseries"]:
        stamp = int(datetime.fromisoformat(row["time"]).timestamp())
        if stamp < start:
            continue
        if stamp != start + len(hourly["time"]) * 3600 or len(hourly["time"]) == 48:
            break
        values = row["data"]
        if "next_1_hours" not in values:
            break
        conditions = values["next_1_hours"]["summary"]["symbol_code"]
        readings = values["instant"]["details"]
        hourly["time"].append(stamp)
        hourly["weather_code"].append(met_weather_code(conditions))
        hourly["temperature_2m"].append(readings["air_temperature"])
        hourly["apparent_temperature"].append(readings["apparent_air_temperature"])
        hourly["rain_mm"].append(values["next_1_hours"].get("details", {}).get("precipitation_amount"))
    issued = None
    try:
        updated = datetime.fromisoformat(data["properties"]["meta"]["updated_at"])
        if updated.tzinfo is not None and updated <= now:
            issued = int(updated.timestamp())
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return {"hourly": hourly, "daily": solar_schedule(now), "source_issued_at": issued}


def read_cache(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return {}
    except ValueError:
        return None


def write_cache(path, data):
    path.parent.mkdir(exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    temporary.replace(path)


def valid_timestamp(value):
    return type(value) in (int, float) and 0 <= value <= 253402300799


def download_met_forecast():
    cached = read_cache(MET_CACHE)
    requested_at = datetime.now(timezone.utc).timestamp()
    if cached is None or not valid_timestamp(cached.get("retry_at", 0)):
        write_cache(MET_CACHE, {"retry_at": requested_at + 3 * 3600})
        raise ValueError("Repaired the MET Norway cache. Waiting one request interval.")
    if requested_at < cached.get("retry_at", 0):
        if "data" in cached:
            print("Using the cached MET Norway response.", flush=True)
            return cached["data"]
        raise ValueError("MET Norway request interval has not elapsed")
    # Keep the request interval across scheduled runs even when the network call fails.
    retry_at = requested_at + 3 * 3600
    cached["retry_at"] = retry_at
    write_cache(MET_CACHE, cached)
    headers = {
        "User-Agent": "SalaWeather/1.0 (+https://github.com/pob2527/sala-weather)",
        "Accept-Encoding": "gzip",
    }
    if "data" in cached and cached.get("last_modified"):
        headers["If-Modified-Since"] = cached["last_modified"]
    request = Request(MET_URL, headers=headers)
    not_modified = False
    try:
        with urlopen(request, timeout=20) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            data = json.loads(raw)
            response_headers = response.headers
    except HTTPError as error:
        if error.code != 304 or "data" not in cached:
            if error.code in (429, 503) and error.headers.get("Retry-After"):
                delay = error.headers["Retry-After"]
                eligible = requested_at + int(delay) if delay.isdecimal() else parsedate_to_datetime(delay).timestamp()
                cached["retry_at"] = max(retry_at, eligible)
                write_cache(MET_CACHE, cached)
            raise
        data = cached["data"]
        response_headers = error.headers
        not_modified = True
    expires = response_headers.get("Expires")
    if expires:
        retry_at = max(retry_at, parsedate_to_datetime(expires).timestamp())
    write_cache(MET_CACHE, {
        "data": data,
        "last_modified": response_headers.get("Last-Modified", cached.get("last_modified") if not_modified else None),
        "retry_at": retry_at,
    })
    return data


def dwd_measurement(fields, name, index):
    try:
        return float(fields[name][index])
    except (KeyError, IndexError, ValueError):
        return None


def dwd_forecast(archive, now):
    kml = {"kml": "http://www.opengis.net/kml/2.2",
           "dwd": "https://opendata.dwd.de/weather/lib/pointforecast_dwd_extension_V1_0.xsd"}
    with ZipFile(BytesIO(archive)) as package:
        entry, = package.infolist()
        if not entry.filename.endswith("_48455.kml") or entry.file_size > 2_000_000:
            raise ValueError("Unexpected DWD Bangkok station archive")
        root = ElementTree.fromstring(package.read(entry))
    issue = datetime.fromisoformat(root.findtext(".//dwd:IssueTime", namespaces=kml))
    if not timedelta(0) <= now - issue < timedelta(hours=12):
        raise ValueError("DWD Bangkok forecast is stale")
    station = root.find(".//kml:Placemark", kml)
    if station.findtext("kml:name", namespaces=kml) != "48455":
        raise ValueError("Unexpected DWD station")
    times = [
        int(datetime.fromisoformat(node.text).timestamp())
        for node in root.findall(".//dwd:ForecastTimeSteps/dwd:TimeStep", kml)
    ]
    name_attribute = "{" + kml["dwd"] + "}elementName"
    fields = {
        node.attrib[name_attribute]: node.findtext("dwd:value", namespaces=kml).split()
        for node in station.findall(".//dwd:Forecast", kml)
        if node.attrib[name_attribute] in ("TTT", "Td", "FF", "N", "RR1c", "RRL1c", "VV", "ww")
    }
    start = times.index(int(now.timestamp()) // 3600 * 3600)
    end = min(start + 48, len(times) - 1, len(fields["RR1c"]) - 1)
    hourly = {"time": times[start:end], "weather_code": [], "temperature_2m": [],
              "apparent_temperature": [], "rain_mm": [], "visibility_m": []}
    for i in range(start, end):
        temperature = float(fields["TTT"][i]) - 273.15
        dewpoint = float(fields["Td"][i]) - 273.15
        wind = float(fields["FF"][i])
        cloud = float(fields["N"][i])
        # DWD stamps accumulated rain at the end of the hour.
        rain = float(fields["RR1c"][i + 1])
        if not (-60 <= dewpoint <= temperature + 1 and 0 <= wind <= 100
                and 0 <= cloud <= 100 and 0 <= rain <= 200):
            raise ValueError("Invalid DWD weather reading")
        # Steadman shade apparent temperature, using vapour pressure from dewpoint.
        vapour_pressure = 6.105 * exp(17.27 * dewpoint / (237.7 + dewpoint))
        hourly["temperature_2m"].append(round(temperature, 1))
        hourly["apparent_temperature"].append(round(temperature + 0.33 * vapour_pressure - 0.70 * wind - 4, 1))
        liquid = dwd_measurement(fields, "RRL1c", i + 1)
        hourly["rain_mm"].append(rain if liquid is None else liquid)
        hourly["visibility_m"].append(dwd_measurement(fields, "VV", i))
        weather = dwd_measurement(fields, "ww", i)
        if weather is not None and 40 <= weather < 50:
            code = 48 if weather in (48, 49) else 45
        else:
            code = 61 if rain >= 0.1 else 2 if cloud >= 50 else 0
        hourly["weather_code"].append(code)
    return {"hourly": hourly, "daily": solar_schedule(now), "source_issued_at": int(issue.timestamp())}


def retry_times():
    times = read_cache(RETRY_FILE)
    keys = ("Open-Meteo", "DWD", "publisher")
    if times is not None and all(valid_timestamp(times.get(key, 0)) for key in keys):
        return times
    # If a provider's deadline was lost, wait one full retry interval.
    fallback = datetime.now(timezone.utc).timestamp() + 3 * 3600
    repaired = {}
    for key in keys:
        value = times.get(key, 0) if times is not None else None
        repaired[key] = value if valid_timestamp(value) else fallback
    write_cache(RETRY_FILE, repaired)
    print("Repaired invalid forecast retry state.", flush=True)
    return repaired


def set_retry_time(key, stamp):
    times = retry_times()
    times[key] = max(times.get(key, 0), stamp)
    write_cache(RETRY_FILE, times)


def open_provider(url, provider):
    now = datetime.now(timezone.utc).timestamp()
    if now < retry_times().get(provider, 0):
        raise ValueError(f"{provider} is in its retry interval")
    try:
        return urlopen(url, timeout=20)
    except HTTPError as error:
        delay = error.headers.get("Retry-After", "").strip()
        if error.code == 429 or error.code == 503 and delay:
            eligible = now + 3 * 3600
            if delay:
                try:
                    eligible = now + int(delay) if delay.isdecimal() else parsedate_to_datetime(delay).timestamp()
                except (ValueError, TypeError, OverflowError):
                    pass
            set_retry_time(provider, max(now + 60, eligible))
        raise


def download_dwd_forecast(now):
    with open_provider(DWD_URL, "DWD") as response:
        archive = response.read(256_001)
    if len(archive) > 256_000:
        raise ValueError("DWD Bangkok station archive is too large")
    return forecast_payload(dwd_forecast(archive, now), now)


def download_forecast(now):
    for attempt in (1, 2):
        try:
            with open_provider(FORECAST_URL, "Open-Meteo") as response:
                data = json.load(response)
                fetched_at = int(datetime.now(BANGKOK).timestamp())
                forecast = open_meteo_forecast(data, now)
                forecast["source_fetched_at"] = fetched_at
                return forecast, "Open-Meteo", OPEN_METEO_CREDIT
        except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            print(f"Open-Meteo attempt {attempt} failed: {error}", flush=True)
            reason = error.reason if isinstance(error, URLError) else error
            retryable = (
                isinstance(reason, (TimeoutError, ConnectionError, HTTPException))
                or isinstance(error, HTTPError) and error.code in (500, 502, 503, 504)
            )
            if attempt == 1 and retryable and not (isinstance(error, HTTPError) and error.headers.get("Retry-After")):
                print("Retrying Open-Meteo in 60 seconds.", flush=True)
                sleep(60)
                continue
            if os.environ.get("SALA_ENABLE_MET_NORWAY") != "true":
                raise
            break
    print("Trying MET Norway for the Bangkok forecast.", flush=True)
    try:
        raw = download_met_forecast()
        try:
            forecast = forecast_payload(met_forecast(raw, now), now)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError, OSError):
            # Keep the request deadline, but never revalidate unusable data with a 304.
            state = read_cache(MET_CACHE)
            if state and "retry_at" in state:
                write_cache(MET_CACHE, {"retry_at": state["retry_at"]})
            raise
        return forecast, "MET Norway", MET_CREDIT
    except (OSError, HTTPException, ValueError, KeyError, TypeError, EOFError, AttributeError,
            IndexError, OverflowError, ZlibError) as error:
        print(f"MET Norway unavailable: {error}", flush=True)
    print("Trying DWD Bangkok station 48455.", flush=True)
    try:
        return download_dwd_forecast(now), "Deutscher Wetterdienst (DWD)", DWD_CREDIT
    except (BadZipFile, ElementTree.ParseError, OSError, HTTPException, ValueError, KeyError,
            TypeError, AttributeError, IndexError, OverflowError, EOFError, ZlibError) as error:
        raise RuntimeError("All three Bangkok forecast sources failed") from error


def published_in_window(published, now):
    slot = int(now.timestamp()) // 3600 * 3600
    stamp = published["published_at"]
    if type(stamp) is not int or not slot <= stamp <= now.timestamp():
        return False
    validated = forecast_payload(published, datetime.fromtimestamp(stamp, BANGKOK))
    return all(published["hourly"].get(key) == values for key, values in validated["hourly"].items())


def read_published(now):
    for attempt, delay in enumerate((0, 2, 5)):
        if delay:
            sleep(delay)
        try:
            url = f"{PUBLIC_URL}?checked_at={int(now.timestamp())}&attempt={attempt}"
            with urlopen(url, timeout=10) as response:
                return json.load(response)
        except (OSError, HTTPException, ValueError) as error:
            if isinstance(error, HTTPError) and (error.code not in (500, 502, 503, 504)
                                                 or error.headers.get("Retry-After")):
                raise
            if attempt == 2:
                raise


def read_previous(now):
    """A failed comparison must not prevent a fresh, validated forecast."""
    try:
        return read_published(now)
    except HTTPError as error:
        if error.code == 404:
            return None
        if error.code not in (408, 429, 500, 502, 503, 504):
            raise
    except (OSError, HTTPException, ValueError):
        pass
    print("::warning::Live feed unavailable. Checking providers without comparison.", flush=True)
    return {"comparison_unavailable": True}


def check_window():
    """Only write the boolean step output to GitHub's output file."""
    now = datetime.now(BANGKOK)
    previous = read_previous(now)
    Path("previous-weather.json").write_text(json.dumps(previous), encoding="utf-8")
    try:
        current = (os.environ["SKIP_CURRENT"] == "true" and bool(previous)
                   and published_in_window(previous, now))
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError, OSError):
        current = False
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("current=" + str(current).lower(), file=output)


def publication_reason(previous, candidate):
    """Compare matching forecast hours and solar dates, ignoring the moving window edges."""
    if previous is None:
        return "First publication"
    if previous == {"comparison_unavailable": True}:
        return "Live feed unavailable for comparison"
    if not isinstance(previous, dict):
        return "Repair invalid live feed"
    try:
        stamp = datetime.fromtimestamp(previous["published_at"], BANGKOK)
        if stamp.timestamp() > candidate["published_at"]:
            return "Repair future-dated live feed"
        normalized = forecast_payload(previous, stamp)
        if normalized["hourly"] != previous["hourly"]:
            return "Repair incomplete live feed"
        if previous.get("source") != candidate["source"]:
            return "Forecast provider changed"
        if previous.get("source_issued_at") != candidate.get("source_issued_at"):
            return "Provider issue time changed"
        if candidate.get("source_fetched_at") and not previous.get("source_fetched_at"):
            return "Added provider retrieval time"
        for section in ("hourly", "daily"):
            old, new = previous[section], candidate[section]
            indices = {stamp: i for i, stamp in enumerate(old["time"])}
            for j, stamp in enumerate(new["time"]):
                i = indices.get(stamp)
                if i is not None and any(old[key][i] != values[j] for key, values in new.items() if key != "time"):
                    return "Forecast changed: " + section
        hours_left = (previous["hourly"]["time"][-1] - candidate["hourly"]["time"][0]) // 3600 + 1
        if hours_left <= 0:
            return "Previous forecast expired"
        if hours_left < 12 or candidate["daily"]["time"][0] - previous["daily"]["time"][0] > 86400:
            return COVERAGE_EXTENDED
    except (KeyError, ValueError, TypeError, IndexError, OverflowError, OSError, AttributeError):
        return "Repair invalid live feed"
    return ""


def regular_run_published(now):
    try:
        return published_in_window(read_published(now), now)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError):
        return False


def main():
    now = datetime.now(BANGKOK)
    if os.environ.get("SALA_RETRY_RUN") == "true" and regular_run_published(now):
        print("The last scheduled slot already has a valid published forecast.", flush=True)
        return
    times = retry_times()
    if now.timestamp() < times.get("publisher", 0):
        print("All sources failed in a previous run. Waiting for the three-hour retry window.", flush=True)
        return
    # The third hourly check can arrive just before exact provider deadlines.
    # Avoid starting another three-hour wait without a single network attempt.
    if min(times.get("Open-Meteo", 0), times.get("DWD", 0)) > now.timestamp():
        met = read_cache(MET_CACHE) or {}
        deadline = met.get("retry_at", 0)
        if "data" not in met and valid_timestamp(deadline) and deadline > now.timestamp():
            print("All providers are cooling down. Check again next hour.", flush=True)
            return
    try:
        payload, source, credit = download_forecast(now)
    except RuntimeError:
        # Retry in the third hourly window after the failure, even if the clock minute varies.
        set_retry_time("publisher", (int(now.timestamp()) // 3600 + 3) * 3600)
        raise
    payload["source"] = source
    payload["published_at"] = int(now.timestamp())
    if "SALA_PREVIOUS_FEED" in os.environ:
        previous = json.loads(Path(os.environ["SALA_PREVIOUS_FEED"]).read_text())
        reason = publication_reason(previous, payload)
        message = reason or "Unchanged forecast: kept the existing Pages publication"
        print(message, flush=True)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                print(message, file=summary)
        if not reason:
            return
        if reason == COVERAGE_EXTENDED and "source_fetched_at" in payload:
            payload["source_fetched_at"] = previous["source_fetched_at"]
        payload["publication_reason"] = reason
    output = Path("public")
    output.mkdir(exist_ok=True)
    (output / "weather.json").write_text(
        json.dumps(payload, separators=(",", ":"), allow_nan=False), encoding="utf-8"
    )
    (output / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>Sala weather</title>'
        '<a href="weather.json">Bangkok forecast JSON</a> · '
        f'Weather data by {credit}',
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
