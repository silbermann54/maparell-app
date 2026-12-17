#!/usr/bin/env python3
"""Builds Maparell/Resources/Peaks.bin from OpenStreetMap extracts (DEC-158, DEC-162, DEC-310, DEC-323).

Usage: scripts/peaks/build-peaks.py <extract.osm.pbf>... [--output Peaks.bin]
       scripts/peaks/build-peaks.py --from Peaks.bin [--output Peaks.bin]   (re-applies the name rules, new version)

Needs pyosmium; it lives only in the git-ignored build/peaks-venv, never in the app:
  python3 -m venv build/peaks-venv && build/peaks-venv/bin/pip install osmium
  build/peaks-venv/bin/python scripts/peaks/build-peaks.py build/peaks/*.osm.pbf
Inputs are the planet file or several extracts (e.g. every Geofabrik continent, checked against its .md5,
ideally first reduced to their peak nodes); a peak in two overlapping extracts counts once. Reads
`natural=peak` / `natural=volcano` nodes with a `name` or `name:en`.

Names (DEC-310): the shown name is `name`, or `name:en` when `name` is missing or not in Latin letters.
The other names (`name`, `name:en`, `int_name`, `alt_name`, `alt_name:en`, `official_name`) are kept for
the search, `;`-separated, whole names only, at most 255 bytes.
Mountain names (DEC-323): a peak also carries the shown name of the highest peak within 600 m (all of them on
a tie; never a lower one), so the tops on a crater rim are found by the mountain's name ("Fuji" → Kengamine).

File format (little endian), read by PeakFile.swift:
  header  "MPK2", version u32 (data date YYYYMMDD), tile count u32, peak count u32
  index   per tile, sorted by key: key u32, offset u32, compressed length u32, raw length u32, peak count u32
          key = (floor(lat) + 90) * 360 + (floor(lon) + 180); offset counts from the end of the index
  tiles   raw DEFLATE of records: id i64, lat i32 (1e-6°), lon i32, height i16 (-32768 = unknown),
          name length u8, name UTF-8, alternate names length u8, alternate names UTF-8
Data © OpenStreetMap contributors, ODbL 1.0.
"""

import datetime
import math
import re
import struct
import sys
import unicodedata
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "Maparell" / "Resources" / "Peaks.bin"
UNKNOWN_HEIGHT = -32768
MAX_NAME_BYTES = 255
MOUNTAIN_RADIUS_METERS = 600
METERS_PER_DEGREE = 111_320
OTHER_NAME_TAGS = ("name", "name:en", "int_name", "alt_name", "alt_name:en", "official_name")
HEIGHT = re.compile(r"^\s*(-?\d{1,3}(?:,\d{3})+|-?\d+(?:[.,]\d+)?)\s*(m|meters?|ft|feet|')?\s*$", re.IGNORECASE)


def parse_height(raw):
    """Meters as an int, or UNKNOWN_HEIGHT for missing, unparsable or implausible values."""
    if not raw:
        return UNKNOWN_HEIGHT
    match = HEIGHT.match(raw.split(";")[0])
    if not match:
        return UNKNOWN_HEIGHT
    number, unit = match.groups()
    if re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", number):
        number = number.replace(",", "")
    value = float(number.replace(",", "."))
    if unit and unit.lower() in ("ft", "feet", "'"):
        value *= 0.3048
    if not -450 <= value <= 8900:
        return UNKNOWN_HEIGHT
    return round(value)


def clean_name(raw):
    return " ".join((raw or "").replace(";", " ").split()) if raw else ""


def capped(data):
    if len(data) <= MAX_NAME_BYTES:
        return data
    return data[:MAX_NAME_BYTES].decode("utf-8", "ignore").encode("utf-8")


def is_latin(name):
    """Whether every letter is a Latin letter (with or without accents)."""
    return all(unicodedata.name(ch, "").startswith("LATIN") for ch in name if ch.isalpha())


def names(tags):
    """(shown name, other names) as UTF-8 bytes, or None for a peak without a usable name."""
    local = clean_name(tags.get("name"))
    english = clean_name(tags.get("name:en"))
    shown = english if english and (not local or not is_latin(local)) else local
    if not shown:
        return None
    others, seen = [], {shown.casefold()}
    for tag in OTHER_NAME_TAGS:
        for raw in (tags.get(tag) or "").split(";"):
            name = clean_name(raw)
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                others.append(name)
    joined = b""
    for name in others:
        candidate = (joined + b";" if joined else b"") + name.encode("utf-8")
        if len(candidate) > MAX_NAME_BYTES:
            break
        joined = candidate
    return capped(shown.encode("utf-8")), joined


def tile_key(lat, lon):
    return (math.floor(lat) + 90) * 360 + (min(math.floor(lon), 179) + 180)


def read_peaks(sources):
    """{osm id: (lat, lon, height, shown name, other names)} of every named peak or volcano node."""
    import osmium

    peaks = {}
    for source in sources:
        tags = osmium.filter.TagFilter(("natural", "peak"), ("natural", "volcano"))
        for node in osmium.FileProcessor(str(source), osmium.osm.NODE).with_filter(tags):
            named = names(node.tags)
            location = node.location
            if named and location.valid() and -90 <= location.lat < 90:
                peaks[node.id] = (location.lat, location.lon, parse_height(node.tags.get("ele")), *named)
    return peaks


def read_bin(path):
    """The peaks of an existing Peaks.bin, in the shape read_peaks returns."""
    data = Path(path).read_bytes()
    if data[:4] != b"MPK2":
        raise SystemExit(f"{path} is not an MPK2 peak file")
    tile_count = struct.unpack_from("<I", data, 8)[0]
    tiles_start = 16 + tile_count * 20
    peaks = {}
    for index in range(tile_count):
        _, offset, length, _, count = struct.unpack_from("<IIIII", data, 16 + index * 20)
        raw = zlib.decompress(data[tiles_start + offset:tiles_start + offset + length], -15)
        cursor = 0
        for _ in range(count):
            osm_id, lat, lon, height, name_length = struct.unpack_from("<qiihB", raw, cursor)
            name_end = cursor + 19 + name_length
            others_end = name_end + 1 + raw[name_end]
            peaks[osm_id] = (lat / 1e6, lon / 1e6, height, raw[cursor + 19:name_end], raw[name_end + 1:others_end])
            cursor = others_end
    return peaks


def distance_meters(lat1, lon1, lat2, lon2):
    return math.hypot((lat2 - lat1) * METERS_PER_DEGREE,
                      (lon2 - lon1) * METERS_PER_DEGREE * math.cos(math.radians(lat1)))


def mountain_names(osm_id, peak, grid):
    """Shown names of the highest peaks within MOUNTAIN_RADIUS_METERS that aren't lower than this one."""
    lat, lon, height = peak[:3]
    cell = (math.floor(lat * 100), math.floor(lon * 100))
    cells = [(cell[0] + dx, cell[1] + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)]
    nearby = [
        other for key in cells for other_id, other in grid.get(key, ())
        if other_id != osm_id and other[2] != UNKNOWN_HEIGHT and (height == UNKNOWN_HEIGHT or other[2] >= height)
        and distance_meters(lat, lon, other[0], other[1]) <= MOUNTAIN_RADIUS_METERS
    ]
    top = max((other[2] for other in nearby), default=None)
    return [other[3].decode("utf-8") for other in nearby if other[2] == top]


def add_mountain_names(peaks):
    """Appends each peak's mountain names (DEC-323) to its other names, deduplicated, within the byte cap."""
    grid = {}
    for osm_id, peak in peaks.items():
        grid.setdefault((math.floor(peak[0] * 100), math.floor(peak[1] * 100)), []).append((osm_id, peak))
    result = {}
    for osm_id, (lat, lon, height, name, others) in peaks.items():
        joined = others
        seen = {item.casefold() for item in [name.decode("utf-8"), *others.decode("utf-8").split(";")] if item}
        for extra in mountain_names(osm_id, (lat, lon, height), grid):
            candidate = (joined + b";" if joined else b"") + extra.encode("utf-8")
            if extra.casefold() not in seen and len(candidate) <= MAX_NAME_BYTES:
                seen.add(extra.casefold())
                joined = candidate
        result[osm_id] = (lat, lon, height, name, joined)
    return result


def file_version(sources):
    """YYYYMMDD from a planet-YYMMDD file name, else today."""
    match = re.search(r"planet-(\d{6})", Path(sources[0]).name)
    if match:
        return int("20" + match.group(1))
    return int(datetime.date.today().strftime("%Y%m%d"))


def write(peaks, version, output):
    tiles = {}
    for osm_id, (lat, lon, height, name, others) in sorted(peaks.items()):
        record = struct.pack("<qiihB", osm_id, round(lat * 1e6), round(lon * 1e6), height, len(name)) + name
        record += struct.pack("<B", len(others)) + others
        tiles.setdefault(tile_key(lat, lon), []).append(record)
    index, blobs, offset = [], [], 0
    for key in sorted(tiles):
        raw = b"".join(tiles[key])
        compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
        blob = compressor.compress(raw) + compressor.flush()
        index.append(struct.pack("<IIIII", key, offset, len(blob), len(raw), len(tiles[key])))
        blobs.append(blob)
        offset += len(blob)
    header = b"MPK2" + struct.pack("<III", version, len(index), len(peaks))
    output.write_bytes(header + b"".join(index) + b"".join(blobs))
    known = sum(1 for peak in peaks.values() if peak[2] != UNKNOWN_HEIGHT)
    named = sum(1 for peak in peaks.values() if peak[4])
    size = output.stat().st_size / 1_000_000
    print(f"{len(peaks)} peaks ({known} with height, {named} with other names) in {len(index)} tiles, "
          f"{size:.1f} MB → {output}")


if __name__ == "__main__":
    arguments = sys.argv[1:]
    destination = OUTPUT
    if "--output" in arguments:
        position = arguments.index("--output")
        destination = Path(arguments[position + 1])
        del arguments[position:position + 2]
    if "--from" in arguments:
        position = arguments.index("--from")
        source = arguments[position + 1]
        write(add_mountain_names(read_bin(source)), file_version([source]), destination)
    elif arguments:
        write(add_mountain_names(read_peaks(arguments)), file_version(arguments), destination)
    else:
        raise SystemExit(__doc__)
