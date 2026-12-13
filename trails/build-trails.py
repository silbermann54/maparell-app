#!/usr/bin/env python3
"""Builds Maparell/Resources/Trails.bin from reduced OpenStreetMap extracts (DEC-372, DEC-376).

Usage: build/peaks-venv/bin/python scripts/trails/build-trails.py build/trails/*-trails.osm.pbf [--output Trails.bin]
The inputs come from reduce-trails.py (one per continent extract; overlaps count once).

Trails: named `route=hiking` / `route=foot` relations of the networks iwn, nwn, rwn, plus their named parent
routes. A stage whose name starts with its parent's name ("Camino Francés - 03 …" in "Camino Francés") is folded
into the parent, so workouts are named after the main trail; other stages stay trails of their own. A trail's
lines are the ways of the relation and of all relations below it, joined end to end and simplified.

Short code and whole length (DEC-403): the `ref` of the trail or, failing that, of the nearest relation above it
(at most 8 characters, at least one letter, no dot: "E4", not "E4.006" or "3"), and the length of the longest trail
above it, so the app can tell a short walk along a section of the E4 from walking a whole trail.

Names: `name` plus `name:en`, `name:de`, `name:fr`, `name:es`, `name:it` when they differ (the app picks one).

File format (little endian), read by TrailFile.swift:
  header  "MTR2", version u32 (data date YYYYMMDD), trail count u32, tile count u32,
          table compressed length u32, table raw length u32
  index   per tile, sorted by key: key u32, offset u32, compressed length u32, raw length u32
          key = (floor(lat) + 90) * 360 + (floor(lon) + 180); offset counts from the end of the table
  table   raw DEFLATE of, per trail in index order: OSM relation id i64, length u32 (meters),
          whole length u32 (meters), short code length u8, short code UTF-8 (0 = none), name count u8, then per name: language length u8, language ASCII ("" = local name),
          name length u8, name UTF-8
  tiles   raw DEFLATE of: piece count varint, then per piece: trail index varint, point count varint,
          points as zigzag varints of 1e-5° steps: the first relative to the tile's south-west corner,
          the others to the previous point (latitude, then longitude)
A piece is the part of a line inside one tile, plus the first point beyond each edge, so no segment is lost.
Data © OpenStreetMap contributors, ODbL 1.0.
"""

import datetime
import math
import struct
import sys
import unicodedata
import zlib
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "Maparell" / "Resources" / "Trails.bin"
NETWORKS = {"iwn", "nwn", "rwn"}
ROUTES = {"hiking", "foot"}
LANGUAGES = ("en", "de", "fr", "es", "it")
SIMPLIFY_METERS = 30
METERS_PER_DEGREE = 111_320
STEP = 1e-5
MAX_NAME_BYTES = 255


def clean(raw):
    return " ".join((raw or "").replace(";", " ").split())


def folded(name):
    text = unicodedata.normalize("NFKD", name.casefold())
    return "".join(ch for ch in text if ch.isalnum())


def read_relations(sources):
    """{id: (tags, [(type, ref)])} of every relation in the reduced files."""
    import osmium

    relations = {}
    for source in sources:
        for relation in osmium.FileProcessor(str(source), osmium.osm.RELATION):
            if relation.id in relations:
                continue
            tags = {tag.k: tag.v for tag in relation.tags}
            members = [(member.type, member.ref) for member in relation.members]
            relations[relation.id] = (tags, members)
    return relations


def is_named_route(tags):
    is_route = tags.get("route") in ROUTES or (tags.get("type") == "superroute" and "route" not in tags)
    return is_route and bool(clean(tags.get("name")) or clean(tags.get("name:en")))


def display_key(tags):
    return folded(clean(tags.get("name")) or clean(tags.get("name:en")))


def find_parents(relations):
    """{relation id: [ids of the relations it is a member of]}."""
    parents = {}
    for relation_id, (_, members) in relations.items():
        for member_type, ref in members:
            if member_type == "r" and ref in relations:
                parents.setdefault(ref, []).append(relation_id)
    return parents


def find_trails(relations, parents):
    """{trail id: set of relation ids below it (itself included)}."""

    def fold(relation_id):
        seen = {relation_id}
        current = relation_id
        while True:
            key = display_key(relations[current][0])
            parent = next(
                (p for p in parents.get(current, []) if p not in seen and is_named_route(relations[p][0])
                 and len(display_key(relations[p][0])) >= 3 and key.startswith(display_key(relations[p][0]))),
                None)
            if parent is None:
                return current
            seen.add(parent)
            current = parent

    def named_self_or_parents(relation_id):
        if is_named_route(relations[relation_id][0]):
            return [relation_id]
        return [p for p in parents.get(relation_id, []) if is_named_route(relations[p][0])]

    tops = set()
    for relation_id, (tags, _) in relations.items():
        if tags.get("route") not in ROUTES or tags.get("network") not in NETWORKS:
            continue
        for named in named_self_or_parents(relation_id):
            tops.add(fold(named))
            tops.update(fold(p) for p in parents.get(named, []) if is_named_route(relations[p][0]))
    return {top: descendants(top, relations) for top in tops}


def ancestor_levels(relation_id, parents):
    """The relation, then the relations directly above it, then those above them, … (each once)."""
    seen, level = {relation_id}, [relation_id]
    while level:
        yield level
        level = [p for r in level for p in parents.get(r, []) if p not in seen]
        seen.update(level)


def short_code(tags):
    ref = clean(tags.get("ref"))
    return ref if len(ref) <= 8 and "." not in ref and any(ch.isalpha() for ch in ref) else ""


def family(trail_id, relations, parents, lengths):
    """(short code, whole length) of a trail, see the module notes."""
    code, whole = "", lengths[trail_id]
    for level in ancestor_levels(trail_id, parents):
        code = code or next((c for c in (short_code(relations[r][0]) for r in sorted(level)) if c), "")
        whole = max([whole] + [lengths[r] for r in level if r in lengths])
    return code, whole


def descendants(top, relations):
    found, stack = {top}, [top]
    while stack:
        for member_type, ref in relations[stack.pop()][1]:
            if member_type == "r" and ref in relations and ref not in found:
                found.add(ref)
                stack.append(ref)
    return found


def read_ways(sources, wanted):
    """{way id: array of lat, lon in 1e-5° steps} for the wanted ways, with node locations."""
    import osmium

    ways = {}
    for source in sources:
        processor = osmium.FileProcessor(str(source), osmium.osm.NODE | osmium.osm.WAY).with_locations()
        for obj in processor:
            if not obj.is_way() or obj.id not in wanted or obj.id in ways:
                continue
            points = array("i")
            for node in obj.nodes:
                if node.location.valid():
                    points.append(round(node.location.lat / STEP))
                    points.append(round(node.location.lon / STEP))
            if len(points) >= 4:
                ways[obj.id] = points
    return ways


def chains(way_ids, ways):
    """The ways joined into as few lines as possible, each a list of (lat, lon) steps."""
    pieces = [list(zip(ways[w][0::2], ways[w][1::2])) for w in sorted(way_ids) if w in ways]
    ends = {}
    for index, piece in enumerate(pieces):
        ends.setdefault(piece[0], []).append(index)
        ends.setdefault(piece[-1], []).append(index)
    used = [False] * len(pieces)

    def extend(line):
        while True:
            candidates = [i for i in ends.get(line[-1], []) if not used[i]]
            if not candidates:
                return line
            index = candidates[0]
            used[index] = True
            piece = pieces[index]
            line.extend(piece[1:] if piece[0] == line[-1] else reversed(piece[:-1]))

    result = []
    for index, piece in enumerate(pieces):
        if used[index]:
            continue
        used[index] = True
        line = extend(list(piece))
        line.reverse()
        result.append(extend(line))
    return result


def meters(a, b):
    lat = (a[0] + b[0]) / 2 * STEP
    return math.hypot((b[0] - a[0]) * STEP * METERS_PER_DEGREE,
                      (b[1] - a[1]) * STEP * METERS_PER_DEGREE * math.cos(math.radians(lat)))


def simplify(line, tolerance=SIMPLIFY_METERS):
    """Douglas-Peucker in a local flat projection."""
    if len(line) < 3:
        return line
    scale = math.cos(math.radians(line[0][0] * STEP))
    xy = [(p[1] * scale, p[0]) for p in line]
    limit = tolerance / (STEP * METERS_PER_DEGREE)
    keep = {0, len(line) - 1}
    stack = [(0, len(line) - 1)]
    while stack:
        first, last = stack.pop()
        (x1, y1), (x2, y2) = xy[first], xy[last]
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        worst, worst_index = 0.0, None
        for index in range(first + 1, last):
            x, y = xy[index]
            if length == 0:
                distance = math.hypot(x - x1, y - y1)
            else:
                t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / (length * length)))
                distance = math.hypot(x - (x1 + t * dx), y - (y1 + t * dy))
            if distance > worst:
                worst, worst_index = distance, index
        if worst_index is not None and worst > limit:
            keep.add(worst_index)
            stack.extend(((first, worst_index), (worst_index, last)))
    return [line[i] for i in sorted(keep)]


def tile_key(point):
    lat = math.floor(point[0] * STEP + 1e-9)
    lon = math.floor(point[1] * STEP + 1e-9)
    return (min(max(lat, -90), 89) + 90) * 360 + (min(max(lon, -180), 179) + 180)


def split_by_tile(line):
    """[(tile key, points)], each piece keeping the neighbouring point beyond its tile's edges."""
    pieces = []
    start = 0
    for index in range(1, len(line) + 1):
        if index == len(line) or tile_key(line[index]) != tile_key(line[start]):
            piece = line[max(start - 1, 0):min(index + 1, len(line))]
            if len(piece) >= 2:
                pieces.append((tile_key(line[start]), piece))
            start = index
    return pieces


def varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def zigzag(value):
    return varint((value << 1) ^ (value >> 63))


def encode_piece(trail_index, key, points):
    south = (key // 360 - 90) * round(1 / STEP)
    west = (key % 360 - 180) * round(1 / STEP)
    out = bytearray(varint(trail_index) + varint(len(points)))
    previous = (south, west)
    for point in points:
        out += zigzag(point[0] - previous[0]) + zigzag(point[1] - previous[1])
        previous = point
    return bytes(out)


def names(tags):
    """[(language, name)]: the local name first ("" = local), then other languages that differ."""
    local = clean(tags.get("name"))
    result = [("", local)] if local else []
    seen = {local.casefold()} if local else set()
    for language in LANGUAGES:
        name = clean(tags.get(f"name:{language}"))
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            result.append((language, name))
    return [(language, name.encode("utf-8")[:MAX_NAME_BYTES].decode("utf-8", "ignore")) for language, name in result]


def deflate(raw):
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    return compressor.compress(raw) + compressor.flush()


def build(sources, output, version):
    relations = read_relations(sources)
    parents = find_parents(relations)
    trails = find_trails(relations, parents)
    way_ids = {t: {ref for r in members for k, ref in relations[r][1] if k == "w"} for t, members in trails.items()}
    ways = read_ways(sources, set().union(*way_ids.values()))
    way_lengths = {w: sum(meters(a, b) for a, b in zip(zip(p[0::2], p[1::2]), zip(p[2::2], p[3::2])))
                   for w, p in ways.items()}
    lengths = {t: sum(way_lengths.get(w, 0) for w in ids) for t, ids in way_ids.items()}
    table, tiles, kept = bytearray(), {}, 0
    for trail_id in sorted(trails):
        lines = chains(way_ids[trail_id], ways)
        trail_names = names(relations[trail_id][0])
        if not lines or not trail_names:
            continue
        code, whole = family(trail_id, relations, parents, lengths)
        encoded_code = code.encode("utf-8")
        table += struct.pack("<qII", trail_id, min(round(lengths[trail_id]), 0xFFFFFFFF), min(round(whole), 0xFFFFFFFF))
        table += struct.pack("<B", len(encoded_code)) + encoded_code + struct.pack("<B", len(trail_names))
        for language, name in trail_names:
            encoded = name.encode("utf-8")
            table += struct.pack("<B", len(language)) + language.encode("ascii") + struct.pack("<B", len(encoded))
            table += encoded
        for line in lines:
            for key, piece in split_by_tile(simplify(line)):
                tiles.setdefault(key, []).append(encode_piece(kept, key, piece))
        kept += 1
    table_blob = deflate(bytes(table))
    index, blobs, offset = [], [], 0
    for key in sorted(tiles):
        raw = varint(len(tiles[key])) + b"".join(tiles[key])
        blob = deflate(raw)
        index.append(struct.pack("<IIII", key, offset, len(blob), len(raw)))
        blobs.append(blob)
        offset += len(blob)
    header = b"MTR2" + struct.pack("<IIIII", version, kept, len(index), len(table_blob), len(table))
    output.write_bytes(header + b"".join(index) + table_blob + b"".join(blobs))
    size = output.stat().st_size / 1_000_000
    print(f"{kept} trails from {len(relations)} relations, {len(ways)} ways, {len(index)} tiles, "
          f"{size:.1f} MB → {output}")


if __name__ == "__main__":
    arguments = sys.argv[1:]
    destination = OUTPUT
    if "--output" in arguments:
        position = arguments.index("--output")
        destination = Path(arguments[position + 1])
        del arguments[position:position + 2]
    if not arguments:
        raise SystemExit(__doc__)
    today = int(datetime.date.today().strftime("%Y%m%d"))
    build(arguments, destination, today)
