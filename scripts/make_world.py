"""Build jensen/static/world.js from a Natural Earth land GeoJSON (public domain).

Usage: python scripts/make_world.py scripts/ne_110m_land.geojson
Equirectangular projection onto 1000 x 500. Antarctica is dropped.
"""
import json
import sys


def xy(lon, lat):
    return (lon + 180) / 360 * 1000, (90 - lat) / 180 * 500


parts = []
for f in json.load(open(sys.argv[1]))["features"]:
    g = f["geometry"]
    polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
    for poly in polys:
        for ring in poly:
            pts = [xy(float(p[0]), float(p[1])) for p in ring]
            if all(y > 460 for _, y in pts):
                continue
            parts.append("M" + "L".join(f"{x:.1f},{y:.1f}" for x, y in pts) + "Z")
open("jensen/static/world.js", "w").write("window.WORLD_PATH=" + json.dumps("".join(parts)) + ";\n")
