"""Offline end-to-end scene test — no Overpass, no network.

Overpass mirrors 502/504 regularly (PLAN §5.4), which blocks the whole matrix
and makes visual regressions impossible to check on a bad day. This builds a
hand-authored city from synthetic OSM *elements* (so overpass.parse is
exercised too), runs the full build, asserts the v0.9 road pipeline, and
renders fixed cameras — a stable A/B target for look changes.

    blender --background --factory-startup --python test_offline_scene.py -- <outdir> [preset]

CB_NO_TEXTURES=1 forces the procedural material path.
"""
import json
import math
import os
import sys

import bpy

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
OUT = argv[0] if argv else os.path.join(HERE, "renders")
PRESET = argv[1] if len(argv) > 1 else "GOLDEN"
WETNESS = float(argv[2]) if len(argv) > 2 else 0.0
os.makedirs(OUT, exist_ok=True)

import citybuilder_osm  # noqa: E402
from citybuilder_osm import build, overpass  # noqa: E402

RADIUS = 260

# ---------------------------------------------------------------------------
# Synthetic OSM elements. Coordinates are METRES: the projector below is the
# identity, so "lon" is x (east) and "lat" is y (north).
# ---------------------------------------------------------------------------
_eid = [1000]


def _next_id():
    _eid[0] += 1
    return _eid[0]


def way(tags, pts, closed=False):
    ring = list(pts) + ([pts[0]] if closed and pts[0] != pts[-1] else [])
    return {"type": "way", "id": _next_id(), "tags": dict(tags),
            "geometry": [{"lat": float(y), "lon": float(x)} for x, y in ring]}


def node(tags, x, y):
    return {"type": "node", "id": _next_id(), "lat": float(y), "lon": float(x),
            "tags": dict(tags)}


def rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


GRID_X = (-240, -120, 0, 120, 240)     # vertical streets
GRID_Y = (-240, -120, 0, 120, 240)     # horizontal streets


def _line(els, tags, name, axis, fixed, coords):
    """Emit one street as consecutive ways BETWEEN crossings.

    Real OSM splits a way at every junction node, and roadnet detects junctions
    from shared way ENDPOINTS — a single way crossing another mid-span produces
    no junction at all, which is exactly what a naive fixture gets wrong.
    """
    for i in range(len(coords) - 1):
        a, b = coords[i], coords[i + 1]
        pts = ([(fixed, a), (fixed, b)] if axis == "y"
               else [(a, fixed), (b, fixed)])
        els.append(way({**tags, "name": name}, pts))


def elements():
    els = []
    # --- the grid: 4-lane arterials crossing residential streets ------------
    _line(els, {"highway": "secondary", "lanes": "4", "width": "14",
                "maxspeed": "50"}, "Grand Avenue", "x", 0, GRID_X)
    _line(els, {"highway": "primary", "lanes": "4", "width": "15"},
          "Central Boulevard", "y", 0, GRID_Y)
    # one-way 3-lane trunk: lane separators, no centre line
    _line(els, {"highway": "trunk", "lanes": "3", "width": "11",
                "oneway": "yes"}, "North Spur", "y", -120, GRID_Y)
    _line(els, {"highway": "residential"}, "Cross South", "x", -120, GRID_X)
    _line(els, {"highway": "residential"}, "Cross North", "x", 120, GRID_X)
    _line(els, {"highway": "residential"}, "Side East", "y", 120, GRID_Y)

    # a sweeping curve between two grid nodes: crown, superelevation, banked
    # decals — endpoints land exactly on (0,120) and (120,0) so it joins
    curve = [(120 + 120 * math.cos(math.radians(a)),
              120 + 120 * math.sin(math.radians(a)))
             for a in range(180, 271, 5)]
    els.append(way({"highway": "tertiary", "lanes": "2", "width": "8.5",
                    "name": "Crescent"}, curve))
    # a cobbled lane and a service road (both must stay unmarked / undecalled)
    els.append(way({"highway": "residential", "surface": "cobblestone",
                    "name": "Old Lane"}, [(-240, 60), (-120, 60)]))
    els.append(way({"highway": "service", "name": "Yard"},
                   [(120, 60), (240, 60)]))

    # --- greenery that overlaps the carriageway (area-cut regression) -------
    els.append(way({"leisure": "park", "name": "Corner Green"},
                   rect(-230, 10, -130, 110), closed=True))
    els.append(way({"landuse": "grass"}, rect(20, -230, 110, -130), closed=True))
    # a pedestrian square swallowing a footway
    els.append(way({"highway": "pedestrian", "area": "yes", "name": "Market"},
                   rect(140, -110, 232, -20), closed=True))
    els.append(way({"highway": "footway"}, [(150, -100), (225, -30)]))

    # --- buildings along the frontages --------------------------------------
    bid = 0
    for (x0, x1, y0, y1, step) in ((-230, -20, 20, 100, 42),
                                   (20, 230, 20, 100, 46),
                                   (-230, -20, -100, -20, 44),
                                   (20, 110, -100, -20, 40)):
        x = x0
        while x + step < x1:
            bid += 1
            lv = 3 + (bid % 6)
            els.append(way({"building": "yes", "building:levels": str(lv)},
                           rect(x + 4, y0, x + step - 6, y1), closed=True))
            x += step
    # one tall landmark to catch the sun
    els.append(way({"building": "office", "building:levels": "22",
                    "name": "Tower One"},
                   rect(150, 130, 200, 185), closed=True))

    # --- retail POIs, so shopfronts are actually in the offline target -------
    # Shopfronts are placed FROM these (shopfronts.plan), so a fixture with no
    # shop=/amenity= nodes builds zero shops and the whole ground-floor retail
    # pass — the newest and largest surface in the scene — goes unrendered and
    # unmeasured. Each node sits ~3 m off a street-facing facade, inside
    # POI_MAX_D, on both sides of Grand Avenue so a driver pose sees a run of
    # them. Names are here because the 3D lettering path only runs on named
    # units, and diacritics exercise the glyph sanitiser.
    SHOPS = (({"shop": "bakery", "name": "Pekarna Nova"}, -206, 17),
             ({"amenity": "cafe", "name": "Kavarna Slavia"}, -164, 17),
             ({"shop": "clothes", "name": "Moda Praha"}, -122, 17),
             ({"shop": "books", "name": "Knihkupectvi"}, -80, 17),
             ({"amenity": "restaurant", "name": "U Zlateho Tygra"}, 44, 17),
             ({"shop": "greengrocer", "name": "Zelenina"}, 90, 17),
             ({"shop": "butcher", "name": "Reznik"}, 136, 17),
             ({"amenity": "pub", "name": "Pivnice"}, 182, 17),
             ({"shop": "supermarket", "name": "Bily Motyl"}, -206, -17),
             ({"amenity": "fast_food", "name": "Bageterie"}, -120, -17),
             ({"shop": "florist", "name": "Kvetiny"}, -60, -17),
             ({"shop": "jewelry", "name": "Klenoty"}, 44, -17))
    for tags, x, y in SHOPS:
        els.append(node(tags, x, y))
    return els


def to_xy(lat, lon):
    return (float(lon), float(lat))


# ---------------------------------------------------------------------------
def main():
    graph = overpass.parse(elements(), to_xy,
                           center={"lat": 50.0870, "lon": 14.4208,
                                   "radius": RADIUS, "name": "Offline fixture"})
    assert len(graph["roads"]) >= 10, len(graph["roads"])
    assert len(graph["buildings"]) >= 15, len(graph["buildings"])

    citybuilder_osm.register()
    scene = bpy.context.scene
    # --factory-startup ships a 2 m cube, a lamp and a camera at the origin —
    # i.e. exactly in the middle of the main junction. Clear them so renders
    # show the city and nothing else.
    for obj in list(bpy.data.objects):
        if not any(c.name.startswith("CityBuilder") for c in obj.users_collection):
            bpy.data.objects.remove(obj, do_unlink=True)
    build.clear_city(bpy.context)
    counts = build.build_scene(bpy.context, graph, {
        "radius": RADIUS, "terrain_mode": "flat", "quality": "med", "seed": 0,
        "framed": True,
        "photo_textures": os.environ.get("CB_NO_TEXTURES") != "1",
        "do_buildings": True, "do_props": True, "do_trees": True,
        "do_landmarks": True, "do_vegetation": True,
        "separate_buildings": False,
        "lighting": PRESET, "atmosphere": True, "edge_bevel": True,
        "do_decals": True, "wetness": WETNESS, "road_wear": 1.0,
        "macro_variation": 1.0,
    })
    print(f"[offline] counts: {json.dumps(counts, default=str)}")

    # ---- Phase 1 / v0.9 road pipeline assertions --------------------------
    def obj(name):
        return bpy.data.objects.get(name)

    def nverts(name):
        o = obj(name)
        return len(o.data.vertices) if o and o.type == "MESH" else 0

    assert nverts("Roads") > 5000, nverts("Roads")
    assert nverts("Junctions") > 500, nverts("Junctions")
    assert nverts("Markings") > 500, nverts("Markings")
    assert counts["roads"] >= 8, counts["roads"]
    assert counts["junctions"] >= 8, counts["junctions"]

    # lane graph: the 4-lane arterial must carry more paint than a 2-lane
    # residential of the same length (this is the Phase 1 [~] item)
    from citybuilder_osm import decals as cb_decals
    from citybuilder_osm import profile as cb_profile
    art = next(r for r in graph["roads"] if r.get("name") == "Grand Avenue")
    res = next(r for r in graph["roads"] if r.get("name") == "Cross South")
    seg_art = {**art, "cls": art["class"], "pts": art["pts"],
               "elev": [0.0] * len(art["pts"]), "internal": False,
               "j_start": None, "j_end": None, "road_idx": 0}
    seg_res = {**res, "cls": res["class"], "pts": res["pts"],
               "elev": [0.0] * len(res["pts"]), "internal": False,
               "j_start": None, "j_end": None, "road_idx": 1}
    assert cb_profile.lane_count(seg_art) == 4, cb_profile.lane_count(seg_art)
    assert cb_profile.lane_boundaries(seg_art), "4-lane arterial has no lane lines"
    assert not cb_profile.lane_boundaries(seg_res), "2-lane street over-painted"
    n_art = len(cb_profile.markings(seg_art)["faces"])
    n_res = len(cb_profile.markings(seg_res)["faces"])
    assert n_art > n_res * 2, (n_art, n_res)
    print(f"[offline] lane graph: arterial {n_art} paint faces vs "
          f"residential {n_res}")

    # decals present, and riding under the paint
    assert counts["decals"] > 40, counts["decals"]
    dec = obj("Road Decals")
    assert dec is not None and len(dec.data.vertices) > 100
    dmats = {m.name for m in dec.data.materials}
    assert any("manhole" in m for m in dmats), dmats
    assert any("patch" in m or "seam" in m or "scuff" in m for m in dmats), dmats

    # cobbled + service roads stay clean
    for name in ("Old Lane", "Yard"):
        r = next(x for x in graph["roads"] if x.get("name") == name)
        s = {**r, "cls": r["class"], "elev": [0.0] * len(r["pts"]),
             "internal": False, "j_start": None, "j_end": None, "road_idx": 2}
        assert not cb_decals.build_decals(s)["faces"], name

    # lighting rig
    if PRESET.upper() != "NONE":
        rig = bpy.data.collections.get("CityBuilder Lighting")
        assert rig is not None, "no lighting rig"
        assert any(o.type == "LIGHT" for o in rig.objects)
        assert bpy.data.objects.get("CB Atmosphere") is not None
        assert scene.view_settings.view_transform in ("AgX", "Filmic")
        sky = [n for n in scene.world.node_tree.nodes if n.type == "TEX_SKY"]
        assert sky, "no sky texture"

    # ground-floor retail actually built. Asserted because the fixture carried
    # no shop POIs until now, so `shops: 0` looked like a pass for months while
    # the entire shopfront pass was absent from the offline target.
    assert counts["shops"] > 0, "no shopfronts built from the fixture POIs"
    assert nverts("Shopfronts") > 500, nverts("Shopfronts")
    assert counts.get("shop_signs", 0) > 0, "no 3D shop lettering"

    # edge bevel reached the road objects
    assert any(m.type == "BEVEL" for m in obj("Roads").modifiers), "no bevel"

    # clip planes
    for cam in bpy.data.cameras:
        assert cam.clip_start >= 0.39, cam.clip_start
    print("[offline] all assertions passed")

    # ---- renders ----------------------------------------------------------
    from mathutils import Vector
    scene.render.engine = "BLENDER_EEVEE"
    scene.render.resolution_x = 1600
    scene.render.resolution_y = 1000

    def shoot(name, loc, look_at, lens=32):
        cd = bpy.data.cameras.new(name)
        cd.lens = lens
        cd.clip_start = 0.4
        cd.clip_end = 6000
        cam = bpy.data.objects.new(name, cd)
        scene.collection.objects.link(cam)
        cam.location = loc
        cam.rotation_euler = (Vector(look_at) - Vector(loc)).to_track_quat(
            "-Z", "Y").to_euler()
        scene.camera = cam
        scene.render.filepath = os.path.join(OUT, f"{name}.png")
        try:
            bpy.ops.render.render(write_still=True)
        except Exception as e:            # EEVEE unavailable → Workbench
            print(f"[offline] EEVEE failed ({e}); Workbench fallback")
            scene.render.engine = "BLENDER_WORKBENCH"
            scene.display.shading.color_type = "MATERIAL"
            bpy.ops.render.render(write_still=True)

    tag = f"{PRESET.lower()}{'_wet' if WETNESS > 0.05 else ''}"
    # driver on the 4-lane arterial, approaching the main crossing
    shoot(f"drive_{tag}", (-62.0, -3.4, 1.55), (60.0, -1.2, 1.2), lens=34)
    # kerbside close-up: bevel, decals, verge, paint wear
    shoot(f"kerb_{tag}", (-34.0, 9.5, 1.7), (26.0, 2.0, 0.2), lens=45)
    # the crossing from above
    shoot(f"junction_{tag}", (0.0, -0.01, 52.0), (0.0, 0.0, 0.0), lens=40)
    # skyline with atmosphere
    shoot(f"aerial_{tag}", (250.0, -250.0, 130.0), (0.0, 20.0, 10.0), lens=35)

    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(OUT, f"offline_{tag}.blend"))
    print(f"[offline] OK — {OUT}")


main()
