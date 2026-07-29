"""Render one bay of every shopfront trade, side by side.

A city render can never show the whole library — the trades it happens to
contain depend on the OSM data. This builds a straight terrace with one bay per
recipe so the variety is reviewable at a glance, and so a regression in any
single trade is visible instead of hiding in a crowd.

    blender -b --factory-startup --python tools/bench_trades.py -- <outdir>
"""
import math
import os
import sys

import bpy
from mathutils import Vector

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
OUT = argv[0] if argv else os.path.join(HERE, "renders")
os.makedirs(OUT, exist_ok=True)

from citybuilder_osm import build, lighting, matlib, shopfronts  # noqa: E402

KINDS = ("bakery", "butcher", "books", "chemist", "greengrocer",
         "cafe", "jewelry", "pub", "clothes", "convenience")
BAY = 6.0
LEN = BAY * len(KINDS)

for ob in list(bpy.data.objects):
    bpy.data.objects.remove(ob, do_unlink=True)
matlib.set_look()
matlib.set_textures({})          # procedural: the bench reviews COLOUR, not PBR

ring = [(0.0, 0.0), (LEN, 0.0), (LEN, 14.0), (0.0, 14.0)]
blds = [{"ring": ring, "height": 17.0}]
roads = [{"class": "residential", "pts": [(-20.0, -9.0), (LEN + 20.0, -9.0)]}]
pois = [{"pos": (BAY * (i + 0.5), -0.6), "family": "retail", "kind": k,
         "name": k.title()} for i, k in enumerate(KINDS)]
units = shopfronts.plan(blds, roads, pois)
# one trade per bay in order, so the render reads left-to-right as the library
units.sort(key=lambda u: u["t0"])
for i, u in enumerate(units):
    u["kind"] = KINDS[i % len(KINDS)]
print(f"[bench] {len(units)} bays, kinds={[u['kind'] for u in units]}")

md = shopfronts.build_units(units, blds, lambda bi: 0.0)
coll = bpy.data.collections.new("Bench")
bpy.context.scene.collection.children.link(coll)
build.meshdata_to_object("Shopfronts", md, coll)
build.meshdata_to_object("Clutter",
                         shopfronts.build_props(units, blds, lambda bi: 0.0), coll)
# a wall behind, so the bays are seen against masonry rather than sky
wall = build.geom.new_meshdata()
build.geom.add_prism(wall, ring, 0.0, 17.0, "building_wall_brick",
                     mat_top="roof_flat")
build.meshdata_to_object("Wall", wall, coll)
ground = build.geom.new_meshdata()
build.geom.add_prism(ground, [(-20.0, -18.0), (LEN + 20.0, -18.0),
                              (LEN + 20.0, 0.0), (-20.0, 0.0)],
                     -0.4, -0.02, "sidewalk", mat_top="sidewalk")
build.meshdata_to_object("Ground", ground, coll)

lighting.apply(bpy.context, "NOON", radius=LEN, fog=False)
scene = bpy.context.scene
scene.render.engine = "BLENDER_EEVEE"
scene.render.resolution_x, scene.render.resolution_y = 2000, 700
if hasattr(scene.eevee, "taa_render_samples"):
    scene.eevee.taa_render_samples = 64

cd = bpy.data.cameras.new("bench")
cd.lens = 38.0
cd.clip_start, cd.clip_end = 0.4, 500.0
cam = bpy.data.objects.new("bench", cd)
scene.collection.objects.link(cam)
scene.camera = cam
for tag, loc, aim, lens in (
        ("all", (LEN / 2.0, -46.0, 6.0), (LEN / 2.0, 0.0, 2.6), 38.0),
        ("half", (LEN * 0.28, -20.0, 3.2), (LEN * 0.28, 0.0, 2.2), 34.0)):
    cam.data.lens = lens
    cam.location = Vector(loc)
    d = Vector(aim) - Vector(loc)
    cam.rotation_euler = d.to_track_quat("-Z", "Y").to_euler()
    scene.render.filepath = os.path.join(OUT, f"trades-bench-{tag}.png")
    bpy.ops.render.render(write_still=True)
    print(f"[bench] {scene.render.filepath}")
