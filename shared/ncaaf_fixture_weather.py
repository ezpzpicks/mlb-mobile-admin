"""Pregame NWS hourly weather for recovered NCAAF fixtures only."""
from datetime import datetime, timedelta, timezone
import json
import math
import re
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

NWS = "https://api.weather.gov"
# Stadium feature coordinates © OpenStreetMap contributors (ODbL).
# https://www.openstreetmap.org/copyright ; feature IDs allow independent review.
STADIUMS = {
    # FAU renamed FAU Stadium to Flagler Credit Union Stadium in 2024:
    # https://fausports.com/facilities/flagler-credit-union-stadium/79
    "3715": ("Flagler Credit Union Stadium", "Boca Raton, FL", 26.3760708, -80.1019601, "America/New_York", "way/342629210"),
    "3886": ("Raymond James Stadium", "Tampa, FL", 27.97596855, -82.5033558, "America/New_York", "way/154387076"),
    "3801": ("LaVell Edwards Stadium", "Provo, UT", 40.2574692, -111.65458195, "America/Denver", "way/36322635"),
    # ESPN's CFP first-round fixtures omit coordinates; preserve exact venue
    # identity and continue to require a verified NWS kickoff-hour observation.
    "3853": ("Neyland Stadium", "Knoxville, TN", 35.9550206, -83.9241185, "America/New_York", "relation/21459078"),
    "3910": ("DKR-Texas Memorial Stadium", "Austin, TX", 30.2838412, -97.7326229, "America/Chicago", "way/128637559"),
    "3948": ("Hard Rock Stadium", "Miami Gardens, FL", 25.9579032, -80.2388497, "America/New_York", "way/171419981"),
    "3628": ("Bank of America Stadium", "Charlotte, NC", 35.2257740, -80.8528276, "America/New_York", "way/180768146"),
    "3992": ("Williams Stadium (VA)", "Lynchburg, VA", 37.3543075, -79.1749196, "America/New_York", "way/897718684"),
    "3971": ("University Stadium (NM)", "Albuquerque, NM", 35.0669178, -106.6282458, "America/Denver", "way/664199247"),
    "3608": ("Allen E. Paulson Stadium", "Statesboro, GA", 32.4121444, -81.7833368, "America/New_York", "way/182052552"),
    "3653": ("Albertsons Stadium", "Boise, ID", 43.6027251, -116.1967837, "America/Boise", "relation/9450532"),
    # Brooks Stadium / Benton Field, not the nearby Springs Brooks baseball venue:
    # https://goccusports.com/sports/2018/5/24/facilities-brooks-stadium-html
    "3654": ("Brooks Stadium (SC)", "Conway, SC", 33.7929364, -79.0174918, "America/New_York", "way/610210985"),
    # Dec. 22 bowls: point inside the mapped playing surface; exact ESPN venue/city required.
    "11946": ("Juan Ramón Loubriel Stadium", "Bayamon", 18.3932652, -66.1508798, "America/Puerto_Rico", "way/778190331"),
    "3652": ("Acrisure Bounce House", "Orlando, FL", 28.6082416, -81.1926254, "America/New_York", "way/157938236"),
    "3766": ("Independence Stadium", "Shreveport, LA", 32.4755822, -93.79196, "America/Chicago", "way/134398065"),
    # Dec. 23 neutral-site bowls: exact ESPN venue/city, OSM stadium features.
    "3616": ("Amon G. Carter Stadium", "Fort Worth, TX", 32.7097507, -97.3680395, "America/Chicago", "way/468819191"),
    "7311": ("Snapdragon Stadium", "San Diego, CA", 32.7842418, -117.1223904, "America/Los_Angeles", "way/1092512810"),
    # Dec. 26 bowls: exact ESPN venue/location; points inside mapped stadiums or field surfaces.
    # Hancock Whitney's field is inside OSM relation/17058985; Tempe is Frank Kush Field.
    "4102": ("Yankee Stadium", "Bronx, NY", 40.82962, -73.9265, "America/New_York", "way/24801630"),
    "4245": ("Fenway Park", "Boston, MA", 42.34668, -71.09734, "America/New_York", "relation/11188464"),
    "6526": ("Hancock Whitney Stadium", "Mobile, AL", 30.696904, -88.192013, "America/Chicago", "way/1241586375"),
    "3947": ("Mountain America Stadium", "Tempe, AZ", 33.42643, -111.93257, "America/Phoenix", "way/30420677"),
    # Remaining known outdoor postseason venues through Jan. 2 ET.
    "3852": ("Navy-Marine Corps Memorial Stadium", "Annapolis, MD", 38.9847567, -76.5070765, "America/New_York", "way/38305512"),
    "7221": ("Protective Stadium", "Birmingham, AL", 33.52785, -86.80906, "America/Chicago", "way/1020016814"),
    "4013": ("Camping World Stadium", "Orlando, FL", 28.5390398, -81.4027504, "America/New_York", "way/400475584"),
    "3712": ("EverBank Stadium", "Jacksonville, FL", 30.32394, -81.63728, "America/New_York", "way/27258894"),
    "3810": ("Nissan Stadium", "Nashville, TN", 36.16652, -86.77138, "America/Chicago", "way/58759639"),
    "3946": ("Sun Bowl", "El Paso, TX", 31.77337, -106.50796, "America/Denver", "way/265062524"),
    "1056": ("Rose Bowl", "Pasadena, CA", 34.16132, -118.16778, "America/Los_Angeles", "way/5208863"),
    "3735": ("Gerald J. Ford Stadium", "Dallas, TX", 32.83785, -96.7828, "America/Chicago", "way/1312507360"),
    # Arizona Stadium renamed Casino Del Sol Stadium in November 2025:
    # https://arizonawildcats.com/news/2025/11/17/football-arizona-athletics-and-casino-del-sol-announce-transformative-60-million-plus-stadium-naming-rights-partnership
    "3619": ("Casino Del Sol Stadium", "Tucson, AZ", 32.22886, -110.94878, "America/Phoenix", "way/31791120"),
    "3805": ("Simmons Bank Liberty Stadium", "Memphis, TN", 35.12111, -89.97741, "America/Chicago", "way/127419516"),
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def instant(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(stamp.utcoffset() is not None, "missing UTC offset")
    return stamp


def numeric(value):
    require(type(value) in (int, float) and math.isfinite(value), "missing or nonfinite measurement")
    return value


def stadium(row):
    require(row.get("Verified Schedule") is True and not row.get("Weather Coordinates Conflict"),
            "unverified or conflicting venue")
    pinned = STADIUMS.get(str(row["Venue ID"]))
    coords = row.get("Latitude"), row.get("Longitude")
    if pinned:
        name, location, lat, lon, zone, feature = pinned
        require((row["Stadium"], row["Location"]) == (name, location), "venue identity conflict")
        if all(v is not None for v in coords):
            require(max(abs(numeric(v) - p) for v, p in zip(coords, (lat, lon))) < 0.002,
                    "venue coordinates disagree with stadium")
        return lat, lon, zone, "https://www.openstreetmap.org/" + feature
    require(row.get("Weather Coordinates Source") and all(v is not None for v in coords),
            "missing verified venue coordinates")
    lat, lon = map(numeric, coords)
    require(-90 < lat < 90 and -180 < lon < 180, "invalid venue coordinates")
    return lat, lon, None, row["Weather Coordinates Source"]


def fetch(url):
    req = Request(url, headers={"Accept": "application/geo+json", "User-Agent": "EZPZ-NCAAF-Builder (ezpzpicks.com)"})
    with urlopen(req, timeout=6) as response:
        require(response.geturl() == url, "unexpected NWS response URL")
        body = response.read(1_000_001)
    require(len(body) <= 1_000_000, "oversized NWS response")
    return json.loads(body)


def inside_grid(geometry, lon, lat):
    if geometry["type"] != "Polygon" or len(geometry["coordinates"]) != 1:
        return False
    ring = geometry["coordinates"][0]
    if len(ring) < 4 or ring[0] != ring[-1]:
        return False
    inside = False
    for (x, y), (xx, yy) in zip(ring, ring[1:]):
        if (y > lat) != (yy > lat) and lon < x + (lat - y) * (xx - x) / (yy - y):
            inside = not inside
    return inside


def _forecast(row, read, clock):
    kickoff = instant(row["Game Time"])
    lat, lon, zone, source = stadium(row)
    lat, lon = round(lat, 4), round(lon, 4)
    url = f"{NWS}/points/{lat},{lon}"
    point = read(url)
    p = point["properties"]
    require(point["id"] == p["@id"] == url and point["geometry"] == {"type": "Point", "coordinates": [lon, lat]},
            "NWS point identity conflict")
    require(re.fullmatch(r"[A-Z0-9]{3}", p["gridId"]) and all(type(p[k]) is int for k in ("gridX", "gridY")),
            "invalid NWS grid")
    hourly = f"{NWS}/gridpoints/{p['gridId']}/{p['gridX']},{p['gridY']}/forecast/hourly"
    require(p["forecastHourly"] == hourly, "NWS hourly grid conflict")
    require(not zone or zone == p["timeZone"], "venue timezone conflict")
    local = ZoneInfo(p["timeZone"])
    product = read(hourly)
    received = clock()
    require(received.utcoffset() is not None and received < kickoff, "forecast received after kickoff")
    require(inside_grid(product["geometry"], lon, lat), "hourly grid does not contain venue")
    data = product["properties"]
    require(data["units"] == "us" and data["forecastGenerator"] == "HourlyForecastGenerator", "wrong forecast product")
    issued, generated = instant(data["updateTime"]), instant(data["generatedAt"])
    # The latest NWS product can still cover the exact kickoff hour when
    # its forecast issue time is older than six hours. Retain the actual
    # issue timestamp instead of rejecting a valid, recently generated
    # product solely for an unchanged forecast. All identity, chronology,
    # product freshness, and exact kickoff-period checks still apply.
    require(issued <= generated <= received
            and received - generated <= timedelta(hours=1), "stale or inconsistent forecast issue time")
    selected = [r for r in data["periods"] if instant(r["startTime"]) <= kickoff < instant(r["endTime"])]
    require(len(selected) == 1, "no unique kickoff hour")
    period = selected[0]
    start, end = instant(period["startTime"]), instant(period["endTime"])
    require(end - start == timedelta(hours=1) and not (start.minute or start.second or start.microsecond)
            and all(t.utcoffset() == t.astimezone(local).utcoffset() for t in (start, end)), "wrong venue hour")
    require(period["temperatureUnit"] == "F", "wrong temperature unit")
    temp = numeric(period["temperature"])
    wind = re.fullmatch(r"(\d+(?:\.\d+)?) mph", period["windSpeed"])
    require(wind is not None, "missing or ambiguous wind in mph")
    wind = numeric(float(wind[1]))
    pop = period["probabilityOfPrecipitation"]
    require(pop["unitCode"] == "wmoUnit:percent", "wrong precipitation unit")
    pct = numeric(pop["value"])
    require(0 <= pct <= 100, "invalid precipitation probability")
    return {"temperature_f": temp, "wind_mph": wind, "precipitation_probability": pct / 100,
            "game_id": row["Game ID"], "venue_id": row["Venue ID"], "venue_coordinates_source": source,
            "kickoff": kickoff.isoformat(), "point": url, "hourly": hourly, "timezone": local.key,
            "start": start.isoformat(), "end": end.isoformat(), "issued": issued.isoformat(),
            "generated": generated.isoformat(), "received": received.isoformat()}


def fixture_forecast(row, read=fetch, clock=lambda: datetime.now(timezone.utc)):
    try:
        return _forecast(row, read, clock)
    except (OSError, LookupError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError(f"New outdoor fixture requires a verified kickoff-hour forecast: {exc}") from exc
