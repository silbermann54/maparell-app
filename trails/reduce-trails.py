#!/usr/bin/env python3
"""Keeps only the hiking routes of an OpenStreetMap extract, with their ways and nodes (DEC-376).

Usage: build/peaks-venv/bin/python scripts/trails/reduce-trails.py <extract.osm.pbf> <output-trails.osm.pbf>

Kept: `route=hiking` / `route=foot` relations of the networks iwn, nwn, rwn, every such relation that has other
relations as members (a trail made of stages, whatever its network), and every `type=superroute` without another
route type (main trails often carry no route tag of their own). The back-reference pass then adds the member
relations, ways and nodes, so build-trails.py can read the small output with node locations.
"""

import sys

import osmium

NETWORKS = {"iwn", "nwn", "rwn"}
ROUTES = {"hiking", "foot"}


def wanted(relation):
    route = relation.tags.get("route")
    if relation.tags.get("type") == "superroute" and route in ROUTES | {None}:
        return True
    if route not in ROUTES:
        return False
    if relation.tags.get("network") in NETWORKS:
        return True
    return any(member.type == "r" for member in relation.members)


def reduce(source, output):
    kept = 0
    with osmium.BackReferenceWriter(output, ref_src=source, overwrite=True, relation_depth=2) as writer:
        routes = osmium.filter.TagFilter(("route", "hiking"), ("route", "foot"), ("type", "superroute"))
        for relation in osmium.FileProcessor(source, osmium.osm.RELATION).with_filter(routes):
            if wanted(relation):
                writer.add_relation(relation)
                kept += 1
    print(f"{kept} routes kept from {source} → {output}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    reduce(sys.argv[1], sys.argv[2])
