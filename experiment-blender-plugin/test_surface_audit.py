"""Surface-stacking audit: find the z-fighting and grass-on-road that make a
built city flicker.

Casts rays straight down on a dense grid. At each hit it peels the stack of
surfaces underneath and reports:
  * COPLANAR    — two surfaces within Z_FIGHT of each other. Counted BOTH across
                  objects and *inside* one object: the city is merged into a few
                  big meshes, so two ribbons overlapping each other is an
                  intra-object pair. The pre-v0.10 audit skipped those, which is
                  why it read "fixed" while 22 % of ribbon length was still
                  duplicated (specs/roads-v3-junctions-and-surfaces.md §1.2).
  * NEAR        — the same, in a 5 cm window: still z-fights at distance, since
                  depth precision falls off with the near/far ratio.
  * ON_ROAD     — the top surface is greenery/terrain but road surface sits
                  within 0.25 m below it (grass drawn over the carriageway).
  * DOUBLE_PAVE — two PAVED surfaces stacked within 0.5 m: duplicated pavement
                  (a separately-mapped sidewalk on the framed one, a plaza slab
                  on a junction pad). Reads as a staircase kerb at driver height.

    blender -b <file.blend> --python test_surface_audit.py -- \
        [grid_step] [half_extent] [--json out.json] [--gate]

--gate exits non-zero when a metric is worse than the spec §5 threshold.
"""
import collections
import json
import os
import sys

import bpy
from mathutils import Vector

argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
JSON_OUT = None
if "--json" in argv:
    i = argv.index("--json")
    JSON_OUT = argv[i + 1]
    del argv[i:i + 2]
GATE = "--gate" in argv
argv = [a for a in argv if not a.startswith("--")]
STEP = float(argv[0]) if argv else 2.0
EXT = float(argv[1]) if len(argv) > 1 else 220.0

Z_FIGHT = 0.03      # surfaces closer than this cannot be resolved reliably
Z_NEAR = 0.05       # ... and this close still fights beyond ~100 m
ON_ROAD_WIN = 0.25  # greenery this close above a road surface reads as "on" it
DOUBLE_PAVE_WIN = 0.5
Z_TOP = 400.0
MAX_LAYERS = 10

ROAD = {"Roads", "Markings", "Junctions", "Road Decals"}
GREEN = {"Areas", "Terrain", "Verge Grass", "Verge Shrubs"}
PAVED_MATS = {"asphalt", "asphalt_old", "paver", "sidewalk", "curb", "concrete",
              "marking_white", "marking_yellow"}

# spec §5 gates
GATES = {"coplanar_cross_object": 10, "coplanar_intra_object": 10,
         "on_road": 0, "double_pave": 20}

deps = bpy.context.evaluated_depsgraph_get()
scene = bpy.context.scene

# only ground-ish collections; buildings/props legitimately stack
WANT = {"CityBuilder Ground", "CityBuilder Roads", "CityBuilder Areas",
        "CityBuilder Junctions", "CityBuilder Vegetation"}
keep = set()
for cname in WANT:
    c = bpy.data.collections.get(cname)
    if c:
        keep |= {o.name for o in c.objects if o.type == "MESH"}
hidden = []
for o in bpy.data.objects:
    if o.type == "MESH" and o.name not in keep and not o.hide_get():
        o.hide_set(True)
        hidden.append(o)
print(f"[audit] probing {sorted(keep)}")


def stack(x, y):
    """Every ground surface under (x, y), top down: [(z, obj name, material)]."""
    out = []
    z = Z_TOP
    for _ in range(MAX_LAYERS):
        hit, loc, _n, face, obj, _m = scene.ray_cast(deps, Vector((x, y, z)),
                                                     Vector((0, 0, -1)))
        if not hit:
            break
        mat = "?"
        try:
            mi = obj.data.polygons[face].material_index
            mat = obj.data.materials[mi].name.replace("CB ", "").replace(" T", "")
        except (IndexError, AttributeError, TypeError):
            pass
        out.append((loc.z, obj.name, mat))
        z = loc.z - 1e-4
        if z < -50.0:
            break
    return out


rep = collections.Counter()
pairs_cross = collections.Counter()
pairs_intra = collections.Counter()
pairs_onroad = collections.Counter()
pairs_double = collections.Counter()
n = 0
steps = int(EXT * 2 / STEP)
for iy in range(steps):
    y = -EXT + iy * STEP
    for ix in range(steps):
        x = -EXT + ix * STEP
        st = stack(x, y)
        if not st:
            continue
        n += 1
        seen = {"cross": False, "intra": False, "near": False,
                "double": False}
        for i in range(len(st) - 1):
            (z0, o0, m0), (z1, o1, m1) = st[i], st[i + 1]
            gap = z0 - z1
            key = tuple(sorted((f"{o0}:{m0}", f"{o1}:{m1}")))
            if gap < Z_FIGHT:
                if o0 == o1:
                    if not seen["intra"]:
                        rep["coplanar_intra_object"] += 1
                        pairs_intra[key] += 1
                        seen["intra"] = True
                elif not seen["cross"]:
                    rep["coplanar_cross_object"] += 1
                    pairs_cross[key] += 1
                    seen["cross"] = True
            if gap < Z_NEAR and not seen["near"]:
                rep["near_5cm"] += 1
                seen["near"] = True
            if (gap < DOUBLE_PAVE_WIN and not seen["double"]
                    and m0 in PAVED_MATS and m1 in PAVED_MATS
                    and not (o0 == o1 and m0 == m1)):
                rep["double_pave"] += 1
                pairs_double[key] += 1
                seen["double"] = True
        top_z, top_o, top_m = st[0]
        if top_o in GREEN:
            for z1, o1, m1 in st[1:]:
                if o1 in ROAD and top_z - z1 <= ON_ROAD_WIN:
                    rep["on_road"] += 1
                    pairs_onroad[(f"{top_o}:{top_m}", f"{o1}:{m1}")] += 1
                    break

pct = lambda v: 100.0 * v / max(1, n)  # noqa: E731
print(f"\n[audit] samples with ground under them: {n} (step {STEP} m, +-{EXT} m)")


def show(label, key, counter, arrow="<->"):
    print(f"[audit] {label}: {rep[key]}  ({pct(rep[key]):.2f} %)")
    for k, v in counter.most_common(10):
        print(f"          {v:6d}  {k[0]} {arrow} {k[1]}")


show(f"COPLANAR (<{Z_FIGHT} m) across DIFFERENT objects",
     "coplanar_cross_object", pairs_cross)
show(f"COPLANAR (<{Z_FIGHT} m) INSIDE one object",
     "coplanar_intra_object", pairs_intra)
print(f"[audit] NEAR (<{Z_NEAR} m, any objects): {rep['near_5cm']} "
      f"({pct(rep['near_5cm']):.2f} %)")
show(f"DOUBLE_PAVE (two paved surfaces within {DOUBLE_PAVE_WIN} m)",
     "double_pave", pairs_double)
show(f"ON_ROAD (greenery within {ON_ROAD_WIN} m over road surface)",
     "on_road", pairs_onroad, arrow="over")

# depth-precision hygiene: build.setup_view_clipping must have run
near = sorted({round(c.clip_start, 3) for c in bpy.data.cameras}) or ["(no cameras)"]
print(f"[audit] camera clip_start values: {near} (want >= 0.4)")

for o in hidden:
    o.hide_set(False)

out = {"samples": n, "step": STEP, "extent": EXT,
       "metrics": {k: rep[k] for k in ("coplanar_cross_object",
                                       "coplanar_intra_object", "near_5cm",
                                       "double_pave", "on_road")},
       "pct": {k: round(pct(rep[k]), 3) for k in ("coplanar_cross_object",
                                                  "coplanar_intra_object",
                                                  "near_5cm", "double_pave",
                                                  "on_road")},
       "pairs": {"cross": {f"{a} <-> {b}": v for (a, b), v in pairs_cross.most_common(20)},
                 "intra": {f"{a} <-> {b}": v for (a, b), v in pairs_intra.most_common(20)},
                 "double": {f"{a} <-> {b}": v for (a, b), v in pairs_double.most_common(20)},
                 "on_road": {f"{a} over {b}": v for (a, b), v in pairs_onroad.most_common(20)}}}
if JSON_OUT:
    json.dump(out, open(JSON_OUT, "w"), indent=1)
    print(f"[audit] json -> {os.path.abspath(JSON_OUT)}")

if GATE:
    bad = [f"  FAIL {k}: {rep[k]} > {lim}" for k, lim in GATES.items()
           if rep[k] > lim]
    print("\n[gate] " + ("all thresholds met" if not bad else "FAILED"))
    for line in bad:
        print(line)
    if bad:
        sys.exit(1)
