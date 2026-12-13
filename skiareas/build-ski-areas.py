#!/usr/bin/env python3
"""Builds Maparell/Resources/SkiAreas.bin from OpenSkiMap's ski area export (DEC-399).

Usage: python3 scripts/skiareas/build-ski-areas.py ski_areas.geojson [--output SkiAreas.bin]
Download the input from https://tiles.openskimap.org/geojson/ski_areas.geojson (OpenSkiMap.org, made from
OpenStreetMap). Only ski areas with an OpenStreetMap source are kept, so the file holds OpenStreetMap data alone.

Ski areas: named, operating (or without a status), offering downhill or nordic skiing. Each keeps its first name
(OpenSkiMap joins several names with ", ") and the rectangle OpenSkiMap fits around its runs and lifts
(`viewportHint`): middle, width across and height along the bearing, the bearing in degrees from north.
A missing bearing or size counts as 0; the app adds a margin around every rectangle.

File format (little endian), read by SkiAreaFile.swift:
  header  "MSK1", version u32 (data date YYYYMMDD), area count u32, table raw length u32
  table   raw DEFLATE of, per area: latitude u32 and longitude u32 of the middle ((degrees + 90 or 180) × 1e5),
          half width u16 and half height u16 (meters), bearing u16 (0.01°), activities u8 (1 downhill, 2 nordic),
          name length u8, name UTF-8
Data © OpenStreetMap contributors, ODbL 1.0.
"""

import datetime
import json
import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "Maparell" / "Resources" / "SkiAreas.bin"
STATUSES = {"operating", None}
ACTIVITIES = {"downhill": 1, "nordic": 2}
MAX_HALF = 0xFFFF


def area(feature):
    """The packed record of one ski area, or None when it is left out."""
    props = feature["properties"]
    if not any(source["type"] == "openstreetmap" for source in props.get("sources", [])):
        return None
    name = (props.get("name") or "").split(", ")[0].strip()
    hint = props.get("viewportHint")
    flags = sum(bit for activity, bit in ACTIVITIES.items() if activity in props.get("activities", []))
    if not name or not hint or not hint.get("center") or not flags or props.get("status") not in STATUSES:
        return None
    encoded = name.encode()[:255].decode(errors="ignore").encode()
    lon, lat = hint["center"]
    return struct.pack(
        "<IIHHHBB",
        round((lat + 90) * 1e5),
        round((lon + 180) * 1e5),
        min(MAX_HALF, round((hint.get("rotatedWidthMeters") or 0) / 2)),
        min(MAX_HALF, round((hint.get("rotatedHeightMeters") or 0) / 2)),
        round(((hint.get("bearing") or 0) % 360) * 100) % 36000,
        flags,
        len(encoded),
    ) + encoded


def main():
    args = sys.argv[1:]
    output = OUTPUT
    if "--output" in args:
        index = args.index("--output")
        output = Path(args[index + 1])
        del args[index : index + 2]
    if len(args) != 1:
        sys.exit(__doc__)
    features = json.loads(Path(args[0]).read_text())["features"]
    records = [record for record in map(area, features) if record]
    table = b"".join(records)
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    compressed = packer.compress(table) + packer.flush()
    version = int(datetime.date.today().strftime("%Y%m%d"))
    output.write_bytes(b"MSK1" + struct.pack("<III", version, len(records), len(table)) + compressed)
    print(f"{len(records)} ski areas of {len(features)}, {output.stat().st_size / 1024:.0f} KB → {output}")


if __name__ == "__main__":
    main()
