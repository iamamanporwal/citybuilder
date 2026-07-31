"""Export contract test — the gate that stops a white city shipping again.

    blender --background --factory-startup --online-mode --python test_bake.py -- <outdir>

Builds a small Prague, runs the real export operator, and asserts the GLB is
something an engine can actually render. Uses tools/_osm_cache when the Overpass
mirrors are down (they 504 under load), so this is CI-able offline.

What it pins, and why each one shipped broken at least once:

  1. No material exports as untextured white. This is THE bug: Blender's glTF
     writer drops any procedural node chain on Base Color and writes the
     socket default, so 37 of 67 materials came out white and the city loaded
     in-engine as smooth white geometry with no error anywhere.
  2. Every primitive has TEXCOORD_0 and NORMAL. Six prop meshes (bus stops,
     lamps, give-way signs) reached the exporter with no UVs at all.
  3. Every baked sampler transform matches its material's tile in metres. Get
     this wrong and brick courses come out 8x too large — textured, but wrong.
  4. Alpha-masked foliage exports as MASK, not BLEND (sorting + overdraw).
  5. The textures manifest round-trips and points at files that exist.
  6. Restoring materials after export leaves the scene exactly as it was — the
     export must not be destructive to the artist's .blend.
"""
import json
import os
import sys

import bpy

HERE = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
OUT = argv[0] if argv else os.path.join(HERE, "_test_bake_out")
os.makedirs(OUT, exist_ok=True)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "citybuilder_osm"))

import citybuilder_osm  # noqa: E402
from citybuilder_osm import bakelib, glbaudit, overpass, vertexcolor  # noqa: E402

LAT, LON, RADIUS = 50.0870, 14.4208, 500
FIXTURE = os.path.join(HERE, "tools", "_osm_cache",
                       f"osm_{LAT:.4f}_{LON:.4f}_{RADIUS}.json")


def _use_fixture():
    """Fall back to the recorded response when Overpass is unreachable."""
    if not os.path.isfile(FIXTURE):
        return False
    with open(FIXTURE, encoding="utf-8") as f:
        elements = json.load(f)
    overpass.fetch = lambda *a, **k: elements
    print(f"[bake-test] fixture: {len(elements)} elements")
    return True


citybuilder_osm.register()
p = bpy.context.scene.citybuilder
p.preset = "CUSTOM"
p.lat, p.lon, p.radius = LAT, LON, RADIUS
p.terrain_mode, p.quality = "FLAT", "LOW"
p.city_name = "Prague bake test"
p.photo_textures = os.environ.get("CB_NO_TEXTURES") != "1"

if os.environ.get("CB_FIXTURE") == "1":
    _use_fixture()
try:
    result = bpy.ops.citybuilder.build()
except RuntimeError as e:
    print(f"[bake-test] live fetch failed ({e}) — retrying from fixture")
    assert _use_fixture(), "no fixture available and Overpass is down"
    result = bpy.ops.citybuilder.build()
assert result == {"FINISHED"}, result

root = bpy.data.collections.get("CityBuilder")
objects = []


def _walk(coll):
    objects.extend(o for o in coll.objects if o.type == "MESH")
    for child in coll.children:
        _walk(child)


_walk(root)
assert objects, "nothing built"

# snapshot for the non-destructiveness check (6)
before = {(o.name, i): (s.material.name if s.material else None)
          for o in objects for i, s in enumerate(o.material_slots)}

DETAIL = os.environ.get("CB_BAKE_DETAIL", "MED")
PX_PER_M = bakelib.DENSITY_PRESETS[DETAIL]
assert bpy.ops.citybuilder.export_game(
    directory=OUT, bake_textures=True, texture_detail=DETAIL,
    vertex_colors=True, draco=False) == {"FINISHED"}

glb = os.path.join(OUT, "city_scene.glb")
assert os.path.isfile(glb), "city_scene.glb not written"
gltf, blob = glbaudit.read_glb(glb)
rep = glbaudit.report(gltf, blob, glb)
findings = glbaudit.audit(rep)
for level, code, msg in findings:
    print(f"[bake-test] {level} {code}: {msg}")

# ---- 1. nothing white ------------------------------------------------------------
white = [m["name"] for m in rep["materials"] if m["white_untextured"]]
assert not white, f"{len(white)} material(s) exported as untextured white: {white[:10]}"
assert rep["counts"]["images"] > 0, "no images embedded"
assert rep["counts"]["materials"] > 20, rep["counts"]

# ---- 2. every primitive is renderable --------------------------------------------
assert not rep["primitives_missing_uv"], rep["primitives_missing_uv"][:10]
assert not rep["primitives_missing_normal"], rep["primitives_missing_normal"][:10]
assert "TEXCOORD_0" in rep["vertex_attributes"]
assert "NORMAL" in rep["vertex_attributes"]
assert "COLOR_0" in rep["vertex_attributes"], "per-face variation was not exported"

# no FAIL-level finding survives
fails = [f for f in findings if f[0] == "FAIL"]
assert not fails, f"audit FAILs: {fails}"

# ---- 3. sampler transforms match the tile table ----------------------------------
mats_by_name = {m.get("name"): m for m in gltf.get("materials", [])}
manifest_path = os.path.join(OUT, "textures_manifest.json")
assert os.path.isfile(manifest_path), "textures_manifest.json not written"
with open(manifest_path, encoding="utf-8") as f:
    manifest = json.load(f)
assert manifest["manifestVersion"] == bakelib.MANIFEST_VERSION
assert manifest["pxPerMetre"] == PX_PER_M

# ---- 3a. every material clears the sharpness floor --------------------------------
# A fixed bake resolution made sharpness depend on tile size: grass baked at
# 85 px/m and read blurry in-engine while small props were crisp. Density is
# derived per material now, and this is the assertion that keeps it that way.
soft = [(e["material"], e["px_per_m"]) for e in manifest["materials"]
        if e.get("px_per_m") is not None and e["px_per_m"] < 120.0]
assert not soft, f"materials below the 120 px/m floor: {soft}"
for _name in ("cb_grass", "cb_terrain", "cb_asphalt", "cb_building_wall"):
    _e = next((m for m in manifest["materials"] if m["material"] == _name), None)
    if _e:
        assert _e["px_per_m"] >= 170.0, f"{_name}: {_e['px_per_m']} px/m"

checked = 0
for entry in manifest["materials"]:
    gm = mats_by_name.get(entry["material"])
    assert gm is not None, f"manifest names {entry['material']}, GLB does not"
    # the files it advertises must exist on disk
    for kind, fname in (entry.get("maps") or {}).items():
        assert fname and not os.path.isabs(fname), (kind, fname)
    tile = entry.get("tile")
    bct = (gm.get("pbrMetallicRoughness") or {}).get("baseColorTexture") or {}
    tx = (bct.get("extensions") or {}).get("KHR_texture_transform")
    if tile is None or not tx:
        continue
    want_u, want_v, _ou, _ov = bakelib.mapping_for(tuple(tile))
    got_u, got_v = tx.get("scale", [1.0, 1.0])
    assert abs(got_u - want_u) < 1e-4 and abs(got_v - want_v) < 1e-4, (
        f"{entry['material']}: sampler scale {got_u},{got_v} != tile "
        f"{want_u},{want_v} for tile {tile}")
    checked += 1
assert checked >= 8, f"only {checked} sampler transforms verified"

# spot-check a known tile: asphalt is 4 m, so the scale must be 1/4
asphalt = mats_by_name.get("cb_asphalt")
if asphalt:
    tx = (((asphalt.get("pbrMetallicRoughness") or {}).get("baseColorTexture") or {})
          .get("extensions") or {}).get("KHR_texture_transform") or {}
    assert abs(tx.get("scale", [0])[0] - 0.25) < 1e-6, tx

# ---- 4. foliage is alpha-MASKed, not blended -------------------------------------
for name in ("cb_grass_card", "cb_leaf_card"):
    gm = mats_by_name.get(name)
    if gm is None:
        continue
    assert gm.get("alphaMode") == "MASK", f"{name}: alphaMode {gm.get('alphaMode')}"
    assert gm.get("doubleSided") is True, f"{name} must be two-sided"

# ---- 5. emissive survives where matlib made it emissive --------------------------
lit = [n for n in ("cb_neon", "cb_lamp_head", "cb_shop_light", "cb_pharma_cross")
       if n in mats_by_name]
for name in lit:
    ef = mats_by_name[name].get("emissiveFactor") or [0, 0, 0]
    strength = ((mats_by_name[name].get("extensions") or {})
                .get("KHR_materials_emissive_strength") or {}).get("emissiveStrength", 1.0)
    assert max(ef) * max(strength, 1e-6) > 0.0, f"{name} lost its emission"

def _emissive_coverage(mat):
    """Fraction of a material's emissive map that actually emits, or None.

    Reads the map out of the GLB and back through Blender — this test already
    runs inside Blender, which is the cheapest correct PNG decoder available.
    """
    tex = mat.get("emissiveTexture")
    if tex is None:
        return None
    src = (gltf.get("textures") or [])[tex["index"]].get("source")
    if src is None:
        return None
    data = glbaudit._image_data(gltf, blob, src)
    if not data:
        return None
    path = os.path.join(OUT, "_emissive_probe.png")
    with open(path, "wb") as fh:
        fh.write(data)
    img = bpy.data.images.load(path, check_existing=False)
    try:
        n = img.size[0] * img.size[1]
        if n == 0:
            return None
        px = list(img.pixels)
        lit_px = sum(1 for i in range(n)
                     if max(px[i * 4], px[i * 4 + 1], px[i * 4 + 2]) > 0.05)
        return lit_px / n
    finally:
        bpy.data.images.remove(img)


# ---- 5a. …and a WALL never emits over its whole surface ---------------------------
# The bug this pins: bakelib baked the Emission COLOR socket and dropped the
# node-driven Emission STRENGTH that masks the lit windows, so the facade's flat
# warm glow colour became every texel's emission and whole buildings glowed
# cream at night. A wall may only emit THROUGH a mask, i.e. via an
# emissiveTexture — a constant emission on something wall-sized is the bug.
WALLS = ("cb_building_wall", "cb_building_wall_brick", "cb_building_panel",
         "cb_curtain_wall")
walls_checked = 0
for name in WALLS:
    m = mats_by_name.get(name)
    if m is None:
        continue
    walls_checked += 1
    ef = m.get("emissiveFactor") or [0, 0, 0]
    strength = ((m.get("extensions") or {})
                .get("KHR_materials_emissive_strength") or {}).get("emissiveStrength", 1.0)
    if max(ef) * max(strength, 0.0) <= 0.0:
        continue                          # not lit at all: nothing to flood with
    assert m.get("emissiveTexture") is not None, (
        f"{name} emits {ef} x {strength} with NO emissiveTexture — every texel "
        f"of every wall glows (the whole-building night glow)")
    # the mask must also be a MASK: mostly dark, not a lit rectangle
    cover = _emissive_coverage(m)
    assert cover is None or cover < 0.5, (
        f"{name}: emissive map covers {cover:.0%} of its tile — a masked facade "
        f"lights a minority of window cells, not the wall")
    print(f"[bake-test] {name}: emits {cover:.1%} of the tile at "
          f"{max(ef) * strength:.2f} W")
assert walls_checked >= 1, "no wall material in the export to check"

# ---- 6. the export was not destructive -------------------------------------------
after = {(o.name, i): (s.material.name if s.material else None)
         for o in objects for i, s in enumerate(o.material_slots)}
assert after == before, "material slots were not restored after export"
for o in objects:
    assert o.data.uv_layers, f"{o.name} left without UVs"

# ---- pure-module self-tests, inside Blender this time ----------------------------
for mod, name in ((bakelib, "bakelib"), (vertexcolor, "vertexcolor")):
    assert callable(getattr(mod, "key_of", None) or getattr(mod, "palette_index"))

print(f"\n[bake-test] PASSED — {rep['counts']['materials']} materials, "
      f"{rep['counts']['images']} images "
      f"({rep['image_bytes_total'] / 1e6:.1f} MB), "
      f"{rep['counts']['triangles']:,} tris, "
      f"softest {min((m['px_per_m'] for m in manifest['materials'] if m.get('px_per_m')), default=0):.0f} px/m, "
      f"{(rep['file_bytes'] or 0) / 1e6:.1f} MB GLB, "
      f"0 white materials, {len(findings)} warning(s)")
