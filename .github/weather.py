"""Writes weather.json: the weather now in the main city of every time zone. The sites read it by the visitor's zone.

Two sources, both free data of the US weather service (NOAA):
- the latest airport reports (METAR), where an airport within 100 km has a fresh one;
- the GFS model for the rest, such as Kyiv, whose airports are silent.
"""
import csv
import datetime
import gzip
import io
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request

REPORTS = "https://aviationweather.gov/data/cache/metars.cache.csv.gz"
MODEL = "https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.{0:%Y%m%d}/{0:%H}/atmos/gfs.t{0:%H}z.pgrb2.0p25.f{1:03d}"
ZONES = "/usr/share/zoneinfo/"


def get(url, **headers):
    request = urllib.request.Request(url, headers={"User-Agent": "lysevych.net weather background", **headers})
    with urllib.request.urlopen(request, timeout=60) as answer:
        return answer.read()


def read(raw):
    """A METAR line becomes a word like "lightsnow" and the wind in metres per second, or None if it says nothing of the sky."""
    # What follows these words is a forecast or a remark, not the weather now.
    now = re.split(r"\s(?:NOSIG|BECMG|TEMPO|RMK)\b", raw)[0]
    words = re.split(r"\d{6}Z", now)[-1].split()
    wind = 0.0
    phenomena = []
    cover = None
    for word in words:
        if m := re.fullmatch(r"(?:\d{3}|VRB)(\d{2,3})(?:G\d{2,3})?(KT|MPS)", word):
            wind = int(m[1]) * (0.5144 if m[2] == "KT" else 1)
        elif re.fullmatch(r"(\+|-)?(MI|BC|PR|DR|BL|SH|TS|FZ)?(DZ|RA|SN|SG|PL|GR|GS|BR|FG|UP|HZ|FU)*", word) and word:
            phenomena.append(word)
        elif re.fullmatch(r"CAVOK|CLR|SKC|NSC|NCD", word):
            cover = cover or 0
        elif m := re.match(r"(FEW|SCT|BKN|OVC|VV)", word):
            cover = max(cover or 0, {"FEW": 1, "SCT": 2, "BKN": 3, "OVC": 3, "VV": 3}[m[1]])
    text = " ".join(phenomena)
    rain = re.search(r"DZ|RA|UP", text)
    snow = re.search(r"SN|SG|PL|GS|GR", text)
    if rain or snow or "TS" in text:
        size = "heavy" if "+" in text else "light" if "-" in text or "DZ" in text else ""
        kind = "sleet" if rain and snow else "snow" if snow else "rain"
        code = size + kind + ("showers" if "SH" in text and (cover or 0) < 3 else "") + ("andthunder" if "TS" in text else "")
    elif re.search(r"(?<!MI)(?<!BC)(?<!PR)FG", text):
        code = "fog"
    elif cover is None:
        return None
    else:
        code = ["clearsky", "fair", "partlycloudy", "cloudy"][cover]
    return code, round(wind, 1)


def zones():
    """Every zone with the place of its city, and the old names that some browsers still use."""
    places = {}
    with open(ZONES + "zone.tab") as table:
        for line in table:
            if line.startswith("#"):
                continue
            _, place, name = line.split("\t")[:3]
            lat, lon = re.fullmatch(r"([+-]\d+)([+-]\d+)", place).groups()
            places[name.strip()] = [
                (-1 if v[0] == "-" else 1) * (int(v[1:n + 1]) + int(v[n + 1:n + 3]) / 60) for v, n in ((lat, 2), (lon, 3))
            ]
    with open(ZONES + "tzdata.zi") as links:
        old = {b: a for kind, a, b in (line.split() for line in links if line.startswith("L ")) if a in places and b not in places}
    return places, old


def distance(a, b):
    """Kilometres between two points."""
    (la, lo), (lb, mo) = [[math.radians(v) for v in p] for p in (a, b)]
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin((mo - lo) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


def reports():
    """The place, the word and the wind from every fresh airport report."""
    found = []
    table = csv.reader(io.TextIOWrapper(gzip.open(io.BytesIO(get(REPORTS)))))
    names = next(table)
    raw, seen, lat, lon = (names.index(n) for n in ("raw_text", "observation_time", "latitude", "longitude"))
    for row in table:
        try:
            place = float(row[lat]), float(row[lon])
            age = time.time() - datetime.datetime.fromisoformat(row[seen].replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if place[0] > -91 and age < 3 * 3600 and (weather := read(row[raw])):
            found.append((place, *weather))
    return found


def model(places):
    """The same for any place, from the newest GFS run that has the present hour."""
    import eccodes

    now = datetime.datetime.now(datetime.timezone.utc).replace(minute=0, second=0, microsecond=0)
    run = now - datetime.timedelta(hours=now.hour % 6)
    for _ in range(4):
        hour = int((now - run).total_seconds() // 3600)
        url = MODEL.format(run, hour)
        try:
            index = get(url + ".idx").decode().splitlines()
            break
        except urllib.error.HTTPError:
            run -= datetime.timedelta(hours=6)
    else:
        raise RuntimeError("no GFS run found")
    when = f"{hour} hour fcst" if hour else "anl"
    wanted = {
        "VIS:surface": "sight", "UGRD:10 m above ground": "u", "VGRD:10 m above ground": "v", "PRATE:surface": "rate",
        "CSNOW:surface": "snow", "CRAIN:surface": "rain", "CICEP:surface": "ice", "CFRZR:surface": "glaze",
        "TCDC:entire atmosphere": "cloud",
    }
    fields = {}
    for line, following in zip(index, index[1:] + [None]):
        _, start, _, name, level, moment = line.split(":")[:6]
        key = wanted.get(f"{name}:{level}")
        if key and moment == when:
            end = int(following.split(":")[1]) - 1 if following else ""
            message = eccodes.codes_new_from_message(get(url, Range=f"bytes={start}-{end}"))
            fields[key] = eccodes.codes_get_values(message)
            eccodes.codes_release(message)
    if missing := set(wanted.values()) - set(fields):
        raise RuntimeError(f"GFS lacks {missing}")
    found = {}
    for name, (lat, lon) in places.items():
        spot = round((90 - lat) * 4) * 1440 + round(lon % 360 * 4) % 1440
        at = {key: float(values[spot]) for key, values in fields.items()}
        rate = at["rate"] * 3600  # millimetres an hour
        if rate >= 0.1:
            size = "light" if rate < 0.5 else "heavy" if rate > 4 else ""
            wet, white = at["rain"] or at["glaze"], at["snow"]
            code = size + ("sleet" if at["ice"] or (wet and white) else "snow" if white else "rain")
        elif at["sight"] < 1000:
            code = "fog"
        else:
            code = ["clearsky", "fair", "partlycloudy", "cloudy"][sum(at["cloud"] > step for step in (15, 40, 80))]
        found[name] = code, round(math.hypot(at["u"], at["v"]), 1)
    return found


def main(target):
    places, old = zones()
    near = reports()
    weather = {}
    for name, place in places.items():
        away, code, wind = min((distance(place, spot), code, wind) for spot, code, wind in near)
        if away < 100:
            weather[name] = code, wind
    rest = {name: place for name, place in places.items() if name not in weather}
    print(len(weather), "zones from airports,", len(rest), "from the model")
    try:
        weather.update(model(rest))
    except Exception as trouble:  # the airports alone are still worth saving
        print("::warning::No model data:", trouble)
    result = {name: [*weather[name], *(round(v, 1) for v in places[name])] for name in weather}
    result.update({name: new for name, new in old.items() if new in result})
    with open(target, "w") as out:
        json.dump({"time": int(time.time()), "zones": result}, out, separators=(",", ":"))


if __name__ == "__main__":
    main(sys.argv[1])
