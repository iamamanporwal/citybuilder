"""Bake the procedural material library down to glTF-safe image textures.

WHY THIS MODULE EXISTS
----------------------
Blender's glTF exporter can only translate a narrow material pattern: an Image
Texture (optionally through UV Map / Mapping) wired straight into a Principled
BSDF socket, plus constant factors. Everything CityBuilder's matlib builds —
Noise, Brick, ColorRamp, Mix, Math, Attribute, White Noise — is outside that
subset. The exporter does not fail on it; it silently drops the link and writes
the socket's *default*, which for Base Color is white. That is why a plugin
export loads in-engine as a clean, smooth, entirely WHITE city.

Measured on a Prague quick build before this module existed: 37 of 67 materials
exported as untextured white, and the 30 that survived did so only because the
exporter reached past the node chain to the raw ambientCG image, discarding the
AO multiply, tint, wear, macro variation and wetness layered on top of it.

THE FIX
-------
Bake each material's real shader graph into images, then rebuild it as a
Principled BSDF whose sockets are fed *directly* by those images. The exporter
then has nothing to guess about, and what the engine renders is what Cycles
rendered.

The bake is a TILE, not a per-object unwrap: every UV in this add-on is in
METRES (road sweeps: u = lateral metres from the centerline; walls: u = metres
along the loop, v = metres up; ground: planar XY world metres), so one baked
tile of T x T metres reproduces the material anywhere in the city at true
physical scale. A Mapping node scaled 1/T does the division, which the exporter
emits as KHR_texture_transform.

What a tile cannot carry — per-face palette tint, large-scale variation, wheel
polish — is restored as vertex colour (COLOR_0) by `vertexcolor.py`, which
every glTF consumer multiplies into base colour for free.

Pure helpers (tile tables, mapping math, cache naming, manifest) hold no bpy
import so they self-test under plain python3:  python3 bakelib.py
"""
import json
import math
import os

try:
    import bpy
except ImportError:  # pure-python context — the tables/math below still work
    bpy = None

try:
    import numpy as np
except ImportError:
    np = None


# ---- tile vocabulary (PURE) ------------------------------------------------------
# A tile is the rectangle of MATERIAL SPACE, in metres, that one baked image
# covers: (u0, u1, v0, v1). It must be a whole number of the pattern's periods
# or the repeat shows a seam. Square unless the material is genuinely
# directional (facades: 2.6 m columns x 3.2 m floors).

DEFAULT_TILE = (0.0, 4.0, 0.0, 4.0)

# Materials whose graph reads UV 0..1 (a fitted image, not a repeating surface).
# These bake at unit scale and get no Mapping node at all.
UNIT_SPACE = frozenset({
    "poster_a", "poster_b", "poster_c", "poster_d",
    "grass_card", "leaf_card",
})

# Tile spans are a sharpness budget as much as a pattern choice: at 256 px/m a
# 12.8 m facade tile would need 3277 px. Halving the repeat to 2 columns x 2
# floors buys 2x the density for the same bytes, and a window grid is openly
# periodic anyway — nobody reads a facade as "wrong" because floor 3 matches
# floor 1. The same argument shrank grass/asphalt: their break-up comes from
# the ~80 m COLOR_0 macro field, not from an enormous tile.
_FACADE_TILE = (0.0, 5.2, 0.0, 6.4)        # 2 columns x 2 floors
_ROAD_TILE = (0.0, 4.0, 0.0, 4.0)
_FINE_TILE = (0.0, 2.0, 0.0, 2.0)

TILES = {
    # carriageway + junction pads
    "asphalt": _ROAD_TILE, "asphalt_old": _ROAD_TILE,
    "marking_white": _ROAD_TILE, "marking_yellow": _ROAD_TILE,
    # road decals (small, high-frequency mess)
    "road_patch": (0.0, 3.0, 0.0, 3.0), "tar_seam": _FINE_TILE,
    "manhole": (0.0, 1.0, 0.0, 1.0), "tyre_scuff": _FINE_TILE,
    # footway / kerb / hard landscaping
    "sidewalk": (0.0, 2.4, 0.0, 2.4),      # 2 x 1.2 m slab rows
    "paver": (0.0, 1.8, 0.0, 1.8),         # 4 x 0.45 m courses
    "curb": _ROAD_TILE, "concrete": DEFAULT_TILE, "stone": DEFAULT_TILE,
    "gravel": DEFAULT_TILE, "sand": (0.0, 3.0, 0.0, 3.0),
    # soft landscaping — the blurriest surfaces in v0.9.5, and the ones a
    # driver camera spends the most pixels on
    "grass": (0.0, 3.0, 0.0, 3.0), "forest_floor": (0.0, 3.0, 0.0, 3.0),
    "terrain": (0.0, 8.0, 0.0, 8.0), "water": (0.0, 8.0, 0.0, 8.0),
    # facades — periodic in the window grid
    "building_wall": _FACADE_TILE, "building_wall_brick": _FACADE_TILE,
    "building_panel": _FACADE_TILE, "curtain_wall": _FACADE_TILE,
    "storefront": (0.0, 2.6, 0.0, 3.2),
    "building_glass": _FINE_TILE,
    # roofs
    "roof_tile": (0.0, 1.4, 0.0, 1.4),     # 4 x 0.35 m courses
    "roof_flat": DEFAULT_TILE, "roof_metal": DEFAULT_TILE,
    "roof_dome": DEFAULT_TILE,
    # shopfronts — everything here is read from ~3 m away, keep the tile tight
    "shop_glass": (0.0, 2.6, 0.0, 3.2), "shop_light": _FINE_TILE,
    "shop_frame": _FINE_TILE, "shop_pier": _FINE_TILE,
    "signboard": (0.0, 2.6, 0.0, 0.8),
    "riser_tile": (0.0, 1.2, 0.0, 1.2), "riser_stone": _FINE_TILE,
    "riser_timber": _FINE_TILE,
    "awning": (0.0, 1.68, 0.0, 1.68),      # 6 x 0.28 m stripes
    "awning_red": (0.0, 1.68, 0.0, 1.68),
    "awning_green": (0.0, 1.68, 0.0, 1.68),
    "awning_ochre": (0.0, 1.68, 0.0, 1.68),
    # vegetation / props
    "bark": (0.0, 1.5, 0.0, 1.5), "leaves": _FINE_TILE,
    "wood": DEFAULT_TILE, "metal": DEFAULT_TILE, "metal_dark": DEFAULT_TILE,
}


def tile_for(key):
    """(u0, u1, v0, v1) in metres, or None when the material is UV-unit space."""
    if key in UNIT_SPACE:
        return None
    return TILES.get(key, DEFAULT_TILE)


# ---- texel density (PURE) --------------------------------------------------------
# A fixed bake resolution is the wrong knob: it makes sharpness depend on how
# big a tile happens to be. At 512 px the 6 m grass tile resolved 85 px/m while
# the 1 m manhole got 512 px/m — grass, terrain and asphalt read visibly soft
# in-engine while small props looked crisp. Texel DENSITY is the thing to hold
# constant; resolution is derived from it.
#
# For reference the ambientCG source maps are 2048 px over ~2 m ~= 1024 px/m,
# so these targets are a deliberate, budgeted step down from the source art.

DENSITY_PRESETS = {"LOW": 128, "MED": 256, "HIGH": 384}
MIN_RES, MAX_RES = 128, 2048
UNIT_RES = {"LOW": 256, "MED": 512, "HIGH": 1024}   # cards/posters (UV 0..1)

_SQRT2 = 1.4142135623730951


def _nearest_pow2(value, min_res=MIN_RES, max_res=MAX_RES):
    """Nearest power of two, geometrically (mipmaps want powers of two).

    Rounding *up* would overshoot badly — a 4.8 m tile needing 1229 px would
    jump to 2048 and quadruple its bytes for detail nobody sees.
    """
    v = max(1.0, float(value))
    p = min_res
    while p < max_res and p * _SQRT2 < v:
        p *= 2
    return max(min_res, min(max_res, p))


def resolution_for(tile, px_per_m=256, min_res=MIN_RES, max_res=MAX_RES,
                   unit_res=512):
    """Bake resolution that gives `px_per_m` across a tile's longest side.

    Clamped at max_res, so an oversized tile degrades to lower density rather
    than to an unshippable texture. `density_of` reports what was actually
    achieved, which is what the manifest records.
    """
    if tile is None:
        return int(unit_res)
    u0, u1, v0, v1 = tile
    span = max(u1 - u0, v1 - v0)
    return _nearest_pow2(span * float(px_per_m), min_res, max_res)


# ---- per-role resolution ceilings (PURE) -----------------------------------------
# Texel density alone is the wrong budget. resolution_for() derives resolution
# from the tile span, so the 5.2 x 6.4 m facade tile lands at 2048 px (~320 px/m)
# — and PNG/JPEG decompress to full RGBA on the GPU, so ~70 materials x ~3 maps
# resides as ~1.1 GB of VRAM while the FILE is only ~60 MB. That is a 20 FPS
# scene regardless of where the camera points, and the file size hides it
# completely (docs/dart-racer-optimization-plan.md §1.3, §W3.2).
#
# At 60 km/h nobody resolves 320 px/m. Ceilings are per ROLE because what a
# driver stares at differs by surface: road and facade fill the screen, a manhole
# never exceeds a few hundred pixels.

ROLE_CEILINGS = {
    "road": 1024,       # carriageway, markings, kerb, sidewalk — always on screen
    "facade": 1024,     # walls, roofs, shopfronts — the other half of the screen
    "ground": 1024,     # grass, terrain, water
    "prop": 512,        # bark, leaves, metal, wood, glass, signage
    "decal": 512,       # manholes, patches, seams, scuffs — small by construction
    "default": 1024,
}

# The ceilings are chosen so nothing a driver looks at falls below this density.
# Verified by the self-test across every entry in TILES: a ceiling that starves a
# road surface is a worse bug than the VRAM it saves, and the road IS the product.
MIN_ACCEPTABLE_PX_PER_M = 120

_ROLE_OF_KEY = {
    "road": ("asphalt", "asphalt_old", "marking_white", "marking_yellow", "curb",
             "sidewalk", "paver", "concrete"),
    "facade": ("building_wall", "building_wall_brick", "building_panel",
               "curtain_wall", "storefront", "building_glass", "roof_tile",
               "roof_flat", "roof_metal", "roof_dome", "shop_glass", "shop_light",
               "shop_frame", "shop_pier", "signboard", "riser_tile",
               "riser_stone", "riser_timber", "awning", "awning_red",
               "awning_green", "awning_ochre"),
    "ground": ("grass", "forest_floor", "terrain", "water", "stone", "gravel",
               "sand"),
    "prop": ("bark", "leaves", "wood", "metal", "metal_dark", "grass_card",
             "leaf_card", "poster_a", "poster_b", "poster_c", "poster_d"),
    "decal": ("road_patch", "tar_seam", "manhole", "tyre_scuff"),
}

_KEY_TO_ROLE = {k: role for role, keys in _ROLE_OF_KEY.items() for k in keys}


def role_of(key):
    """Budget role for a matlib vocabulary key. Unknown keys get "default"."""
    if not key:
        return "default"
    if key in _KEY_TO_ROLE:
        return _KEY_TO_ROLE[key]
    # Tinted/derived variants ("landmark_steel", "building_wall brick") inherit
    # from their leading token so a new variant does not silently fall to
    # "default" and bake at full size.
    head = key.split()[0]
    if head in _KEY_TO_ROLE:
        return _KEY_TO_ROLE[head]
    for role, keys in _ROLE_OF_KEY.items():
        if any(head.startswith(k) or k.startswith(head) for k in keys):
            return role
    return "default"


def ceiling_for(key, ceilings=None):
    """Resolution ceiling in pixels for a material key."""
    table = ROLE_CEILINGS if ceilings is None else ceilings
    return table.get(role_of(key), table.get("default", MAX_RES))


def vram_bytes(res, n_maps, ktx2=False):
    """GPU bytes a material's maps occupy once resident, with a full mip chain.

    PNG/JPEG decompress to RGBA (4 B/px); KTX2 stays compressed (~1 B/px for
    UASTC, ~0.5 for ETC1S — the pessimistic one is assumed).
    """
    per_px = 1.0 if ktx2 else 4.0
    return int(res * res * per_px * n_maps * 4 / 3)


def density_of(tile, res):
    """Texels per metre actually achieved (None for unit-space materials)."""
    if tile is None:
        return None
    u0, u1, v0, v1 = tile
    span = max(u1 - u0, v1 - v0)
    return res / span if span > 0 else None


def mapping_for(tile):
    """Mapping node (scale_u, scale_v, offset_u, offset_v) that sends metres to
    the baked tile's 0..1 range: uv' = uv / span - origin / span."""
    if tile is None:
        return (1.0, 1.0, 0.0, 0.0)
    u0, u1, v0, v1 = tile
    su, sv = 1.0 / (u1 - u0), 1.0 / (v1 - v0)
    return (su, sv, -u0 * su, -v0 * sv)


def key_of(material_name):
    """Vocabulary key behind a cached matlib datablock name.

    "CB asphalt T" -> "asphalt"; "CB landmark_steel #c0362c" -> "landmark_steel";
    anything not minted by matlib returns None so it is left alone.
    """
    if not material_name.startswith("CB "):
        return None
    parts = material_name[3:].split()
    if not parts:
        return None
    out = [parts[0]]
    for p in parts[1:]:
        if p == "T" or p.startswith("#"):
            continue
        out.append(p)
    return " ".join(out) or None


def _slug(text):
    """Filesystem-safe token (material names carry spaces and '#')."""
    return "".join(c if (c.isalnum() or c in "-_") else "_" for c in text)


# Bumped whenever the MEANING of a baked map or factor changes, so a cache
# written by an older add-on is stepped over instead of silently reused. v2:
# the emissive map became normalised radiance (colour x strength) rather than
# the raw Emission Color socket — a v1 facade cache holds a tile that emits on
# every texel, which is the whole-building night glow this version fixes.
BAKE_FORMAT = 2


def cache_dir_for(root, material_name, look_stamp, res):
    """Per-material bake folder. The look stamp is in the path, not the file
    name, so moving the wetness slider builds a fresh set instead of silently
    reusing a dry bake."""
    stamp = _slug(look_stamp or "default")
    return os.path.join(root, "bake", f"v{BAKE_FORMAT}", f"r{int(res)}", stamp,
                        _slug(material_name))


# ---- emissive normalisation (PURE) -----------------------------------------------
# glTF has no "emission strength map". The only per-texel emissive channel is
# the texture, and it is unsigned 8-bit, so it cannot carry a strength above
# 1.0 either:
#
#     emitted = emissiveFactor x emissiveTexture x KHR_materials_emissive_strength
#
# matlib deliberately puts the lit-window MASK on Emission STRENGTH (window
# mask x white-noise gate x 2.0 W) and leaves Emission COLOR a flat warm
# constant (#ffd9a0). Baking the COLOUR socket alone — what this module did
# before BAKE_FORMAT 2 — produced a tile that is uniformly warm everywhere and
# threw the mask away, so every texel of every facade emitted at full strength
# and at night whole buildings glowed cream instead of ~18% of their windows.
#
# So bake the PRODUCT colour x strength: that is the actual radiance and it
# carries the mask. It can exceed 1.0 (neon runs at 12 W), so divide by its
# measured peak to fit 0..1 and hand the peak to the strength extension. The
# decision below is pure so it self-tests without Blender.

EMISSIVE_OFF = 1e-4     # peak radiance at or below this: the material is not lit
EMISSIVE_FLAT = 0.02    # (peak-floor)/peak at or below this: constant, needs no map
# The peak probe only needs statistics, not detail, and it runs at 1 sample on
# a single quad — but it is still a Cycles bake, so cap it.
EMISSIVE_PROBE_RES = 512


def emissive_plan(peak, floor, mean_rgb):
    """How to express a baked radiance range as glTF emission.

    peak/floor are the max/min of the per-texel MAX CHANNEL (so a pure red
    emitter is not judged "varying" because its blue channel is zero);
    mean_rgb is the per-channel mean. Returns

        {"mode": "off" | "constant" | "texture",
         "factor": [r, g, b], "strength": float}

    and for "texture" the map must be written as radiance/peak.
    """
    peak = max(0.0, float(peak))
    if peak <= EMISSIVE_OFF:
        # The mask never fires anywhere on this tile — writing a black emissive
        # map would cost a texture to say nothing.
        return {"mode": "off", "factor": [0.0, 0.0, 0.0], "strength": 0.0}
    spread = (peak - max(0.0, float(floor))) / peak
    if spread <= EMISSIVE_FLAT:
        return {"mode": "constant",
                "factor": [round(min(1.0, max(0.0, float(c) / peak)), 5)
                           for c in mean_rgb],
                "strength": round(peak, 5)}
    return {"mode": "texture", "factor": [1.0, 1.0, 1.0],
            "strength": round(peak, 5)}


# ---- textures manifest (PURE) ----------------------------------------------------

MANIFEST_VERSION = 1


def build_textures_manifest(entries, px_per_m,
                            generator="CityBuilder OSM (Blender)"):
    """entries: [{"material","key","maps":{kind:filename},"tile","factors"}].

    Resolution is per material (derived from px_per_m and the tile), so the
    manifest records the DENSITY TARGET at the top and the resolution actually
    used on each entry.
    """
    resolutions = sorted({e["resolution"] for e in entries
                          if e.get("resolution")})
    # Resident VRAM is the budget that actually decides whether the city runs
    # (§2: 192 MB desktop / 96 MB mobile). It is NOT the download size: PNG/JPEG
    # decompress to full RGBA on the GPU, so a 60 MB bundle can reside as 1.1 GB.
    vram = sum(e.get("vramBytes") or 0 for e in entries)
    ktx2_vram = sum(vram_bytes(e["resolution"], len(e.get("maps") or {}), ktx2=True)
                    for e in entries if e.get("resolution"))
    return {
        "format": "citybuilder-textures",
        "manifestVersion": MANIFEST_VERSION,
        "generator": generator,
        "pxPerMetre": int(px_per_m),
        "resolutions": resolutions,
        "roleCeilings": dict(ROLE_CEILINGS),
        "vram": {
            "residentMB": round(vram / 1e6, 1),
            "residentMBIfKtx2": round(ktx2_vram / 1e6, 1),
            "budgetMB": 192,
            "note": ("residentMB assumes PNG/JPEG, which decompress to RGBA on "
                     "the GPU with a full mip chain. Encode KTX2/Basis "
                     "(tools/ktx2-encode.mjs) to reach residentMBIfKtx2."),
        },
        "colorSpace": {"baseColor": "sRGB", "emissive": "sRGB",
                       "metallicRoughness": "linear", "normal": "linear"},
        "encoding": {"metallicRoughness": "R=occlusion, G=roughness, B=metallic",
                     "normal": "tangent-space, +Y up (OpenGL)"},
        "note": ("Tiles are baked in material space; tile = [u0,u1,v0,v1] in "
                 "METRES. UVs in the GLB are metres, so the sampler transform "
                 "is uv/span - origin/span (exported as KHR_texture_transform). "
                 "tile null = the material samples UV 0..1 directly."),
        "materials": sorted(entries, key=lambda e: e["material"]),
    }


def write_textures_manifest(path, entries, px_per_m):
    doc = build_textures_manifest(entries, px_per_m)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
    return path


# ---- everything below needs Blender ----------------------------------------------

if bpy is not None:

    GAME_PREFIX = "cb_"          # exported material names: cb_asphalt, cb_curb …
    BAKE_PLANE = "CB_BakePlane"
    _BAKE_ATTRS = {"tint": 0.5, "dry": 0.0, "rock": 0.0}   # neutral mid values

    # ---- small helpers ----------------------------------------------------------

    def _principled(mat):
        if not mat or not mat.node_tree:
            return None
        for n in mat.node_tree.nodes:
            if n.type == "BSDF_PRINCIPLED":
                return n
        return None

    def _sock(bsdf, *names):
        """First socket present under any of these names (Blender renames)."""
        for n in names:
            if n in bsdf.inputs:
                return bsdf.inputs[n]
        return None

    # ShaderNodeMix carries one socket per data type all NAMED "A"/"B"/"Result",
    # so inputs["A"] silently returns the Float one. Address them by identifier
    # instead — matlib hit this same trap (see its _in/_outp helpers).
    def _in_id(node, ident):
        for s in node.inputs:
            if s.identifier == ident:
                return s
        raise KeyError(f"{node.bl_idname}: no input {ident!r}")

    def _out_id(node, ident):
        for s in node.outputs:
            if s.identifier == ident:
                return s
        raise KeyError(f"{node.bl_idname}: no output {ident!r}")

    def _const(socket, default=0.0):
        if socket is None:
            return default
        v = socket.default_value
        try:
            return list(v)
        except TypeError:
            return float(v)

    def _is_constant(bsdf):
        """True when nothing the exporter cares about is node-driven — such a
        material needs no bake at all, only factors."""
        for name in ("Base Color", "Roughness", "Metallic", "Normal", "Alpha",
                     "Emission Color", "Emission", "Emission Strength"):
            s = _sock(bsdf, name)
            if s is not None and s.is_linked:
                return False
        return True

    # ---- render state -----------------------------------------------------------

    class _BakeContext:
        """Switches the scene to a deterministic Cycles bake setup and puts it
        back exactly as it was, whatever happens in between."""

        def __init__(self, scene, samples=1):
            self.scene = scene
            self.samples = samples
            self._saved = {}

        def __enter__(self):
            s, r = self.scene, self.scene.render
            self._saved = {
                "engine": r.engine,
                "file_format": r.image_settings.file_format,
                "quality": r.image_settings.quality,
                "margin": r.bake.margin,
                "use_clear": r.bake.use_clear,
                "use_pass_direct": r.bake.use_pass_direct,
                "use_pass_indirect": r.bake.use_pass_indirect,
                "normal_space": r.bake.normal_space,
                "view_transform": s.view_settings.view_transform,
            }
            r.engine = "CYCLES"
            try:
                s.cycles.device = "CPU"
                s.cycles.samples = self.samples
                s.cycles.use_denoising = False
                self._saved["cy_samples"] = self._saved.get("cy_samples")
            except AttributeError:
                pass  # Cycles add-on absent — bake() will raise a clear error
            r.bake.margin = 16
            r.bake.use_clear = True
            r.bake.use_pass_direct = False
            r.bake.use_pass_indirect = False
            r.bake.normal_space = "TANGENT"
            r.image_settings.quality = 95
            # Baked values must land in the image untouched by the view grade.
            s.view_settings.view_transform = "Standard"
            return self

        def __exit__(self, *exc):
            s, r = self.scene, self.scene.render
            r.engine = self._saved["engine"]
            r.image_settings.file_format = self._saved["file_format"]
            r.image_settings.quality = self._saved["quality"]
            r.bake.margin = self._saved["margin"]
            r.bake.use_clear = self._saved["use_clear"]
            r.bake.use_pass_direct = self._saved["use_pass_direct"]
            r.bake.use_pass_indirect = self._saved["use_pass_indirect"]
            r.bake.normal_space = self._saved["normal_space"]
            s.view_settings.view_transform = self._saved["view_transform"]
            return False

    # ---- bake plane -------------------------------------------------------------

    def make_bake_plane(tile, context=None):
        """Quad whose LOCAL coords span the tile in metres and whose UVs span
        0..1 — the two spaces the bake needs, and they are NOT the same space.

        matlib reads TexCoord.Object for noise-driven materials (object space is
        metres for the merged city objects), so the vertices carry metres.

        The UVs, though, must span 0..1: a bake target image always covers UV
        0..1, so a plane unwrapped to 0..5.2 puts four fifths of itself outside
        the image and only the first square metre of the tile is ever written.
        That was live for every UV-driven material — measured on the 5.2 x 6.4 m
        facade tile, frac(v/3.2) never got past 0.31, so the window band was
        never entered and facades baked as blank plaster with no windows at all.
        _remap_uv_to_metres puts the metres back inside the material instead,
        where they can be scaled per tile.
        """
        ctx = context or bpy.context
        u0, u1, v0, v1 = tile if tile else (0.0, 1.0, 0.0, 1.0)
        me = bpy.data.meshes.new(BAKE_PLANE)
        corners = [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]
        me.from_pydata([(u, v, 0.0) for u, v in corners], [], [(0, 1, 2, 3)])
        me.update()
        uvl = me.uv_layers.new(name="UVMap")
        for i, uv in enumerate(((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))):
            uvl.data[i].uv = uv      # same corner order as `corners` above
        # face attributes the facade/vegetation graphs sample
        for name, value in _BAKE_ATTRS.items():
            attr = me.attributes.new(name=name, type="FLOAT", domain="FACE")
            attr.data[0].value = value
        obj = bpy.data.objects.new(BAKE_PLANE, me)
        ctx.scene.collection.objects.link(obj)
        return obj

    def _remap_uv_to_metres(mat, tile):
        """Make every TexCoord.UV in `mat` read METRES on a 0..1 bake plane.

        The bake plane is unwrapped to 0..1 because that is the only UV region a
        bake target image covers (see make_bake_plane), but matlib writes its UV
        materials in metres — u = metres along a wall or across a sweep, v =
        metres up. So insert, per TexCoord node, the exact inverse of the
        sampler transform game_material exports:

            metres = uv * span + origin        (Mapping: scale, then location)
            uv     = metres / span - origin/span   (mapping_for, KHR_texture_transform)

        which makes the bake and the in-engine sample the same function of
        position. Returns the number of TexCoord nodes rewired.
        """
        if not tile:
            return 0        # UNIT_SPACE material: its UV really is 0..1
        u0, u1, v0, v1 = tile
        su, sv = (u1 - u0), (v1 - v0)
        if su <= 0.0 or sv <= 0.0:
            return 0
        nt = mat.node_tree
        count = 0
        for node in list(nt.nodes):
            if node.type != "TEX_COORD" or "UV" not in node.outputs:
                continue
            uv = node.outputs["UV"]
            consumers = [ln.to_socket for ln in uv.links]
            if not consumers:
                continue
            for ln in list(uv.links):
                nt.links.remove(ln)
            mp = nt.nodes.new("ShaderNodeMapping")
            mp.label = "bake UV 0..1 -> metres"
            mp.location = (node.location.x + 160, node.location.y - 320)
            mp.inputs["Scale"].default_value = (su, sv, 1.0)
            mp.inputs["Location"].default_value = (u0, v0, 0.0)
            nt.links.new(uv, mp.inputs["Vector"])
            for socket in consumers:
                nt.links.new(mp.outputs["Vector"], socket)
            count += 1
        return count

    def _select_only(obj, context=None):
        ctx = context or bpy.context
        for o in ctx.view_layer.objects:
            try:
                o.select_set(False)
            except RuntimeError:
                pass
        obj.select_set(True)
        ctx.view_layer.objects.active = obj

    # ---- socket baking ----------------------------------------------------------

    def _new_image(name, res, alpha=False, non_color=False, float_buffer=False):
        """`float_buffer` keeps values above 1.0, which a byte buffer clamps —
        needed to measure a radiance peak (see _radiance_stats)."""
        img = bpy.data.images.get(name)
        if img is not None:
            bpy.data.images.remove(img)
        img = bpy.data.images.new(name, res, res, alpha=alpha,
                                  float_buffer=float_buffer)
        img.colorspace_settings.name = "Non-Color" if non_color else "sRGB"
        return img

    def _bake_into(obj, mat, img, bake_type="EMIT", context=None):
        """Bake `bake_type` from `mat` (already on `obj`) into `img`."""
        nt = mat.node_tree
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.image = img
        tex.location = (600, 400)
        for n in nt.nodes:
            n.select = False
        tex.select = True
        nt.nodes.active = tex
        _select_only(obj, context)
        bpy.ops.object.bake(type=bake_type)
        nt.nodes.remove(tex)

    def _emit_rewire(mat, socket_name):
        """Route a Principled socket through an Emission shader to the output.

        An EMIT bake of that is an exact, unlit, noise-free readout of whatever
        the socket sees — the only way to capture a procedural roughness or a
        node-driven base colour as data rather than as a lit render.
        Returns False when the socket does not exist.
        """
        nt = mat.node_tree
        bsdf = _principled(mat)
        out = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None)
        src = _sock(bsdf, socket_name) if bsdf else None
        if out is None or src is None:
            return False
        emit = nt.nodes.new("ShaderNodeEmission")
        emit.location = (400, -400)
        if src.is_linked:
            nt.links.new(src.links[0].from_socket, emit.inputs["Color"])
        else:
            v = src.default_value
            try:
                rgba = (v[0], v[1], v[2], 1.0)
            except TypeError:
                f = float(v)
                rgba = (f, f, f, 1.0)
            emit.inputs["Color"].default_value = rgba
        nt.links.new(emit.outputs["Emission"], out.inputs["Surface"])
        return True

    def _emit_radiance_rewire(mat, scale=1.0):
        """Route Emission Color x Emission Strength x `scale` to the output.

        This is the emissive equivalent of _emit_rewire and the reason the
        night city stopped glowing: neither socket alone is the emission.
        matlib keeps the colour constant and puts the lit-window mask on the
        STRENGTH, so a colour-only bake returns a fully lit tile (see
        emissive_plan). `scale` normalises the result into the 0..1 a byte
        texture can hold; the peak it was divided by goes to
        KHR_materials_emissive_strength.

        A float socket linked into a colour input broadcasts to RGB, which is
        exactly the greyscale mask this needs. Returns False when the material
        has no emission sockets at all.
        """
        nt = mat.node_tree
        bsdf = _principled(mat)
        out = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None)
        if bsdf is None or out is None:
            return False
        col_s = _sock(bsdf, "Emission Color", "Emission")
        str_s = _sock(bsdf, "Emission Strength")
        if col_s is None and str_s is None:
            return False

        mix = nt.nodes.new("ShaderNodeMix")
        mix.data_type = "RGBA"
        mix.blend_type = "MULTIPLY"
        mix.location = (200, -400)
        _in_id(mix, "Factor_Float").default_value = 1.0

        a = _in_id(mix, "A_Color")
        if col_s is not None and col_s.is_linked:
            nt.links.new(col_s.links[0].from_socket, a)
        else:
            c = col_s.default_value if col_s is not None else (0.0, 0.0, 0.0, 1.0)
            a.default_value = (c[0], c[1], c[2], 1.0)

        b = _in_id(mix, "B_Color")
        if str_s is not None and str_s.is_linked:
            m = nt.nodes.new("ShaderNodeMath")
            m.operation = "MULTIPLY"
            m.location = (0, -560)
            nt.links.new(str_s.links[0].from_socket, m.inputs[0])
            m.inputs[1].default_value = float(scale)
            nt.links.new(m.outputs[0], b)
        else:
            s = (float(str_s.default_value) if str_s is not None else 1.0) * scale
            b.default_value = (s, s, s, 1.0)

        emit = nt.nodes.new("ShaderNodeEmission")
        emit.location = (400, -400)
        nt.links.new(_out_id(mix, "Result_Color"), emit.inputs["Color"])
        nt.links.new(emit.outputs["Emission"], out.inputs["Surface"])
        return True

    # ---- pixel plumbing ---------------------------------------------------------

    def _pixels(img):
        n = img.size[0] * img.size[1] * 4
        if np is not None:
            buf = np.empty(n, dtype=np.float32)
            img.pixels.foreach_get(buf)
            return buf
        buf = [0.0] * n
        img.pixels.foreach_get(buf)
        return buf

    def _set_pixels(img, buf):
        img.pixels.foreach_set(buf)
        img.update()

    def _pack_orm(rough_img, metal_img, res, name, rough_const=0.8,
                  metal_const=0.0):
        """One image, glTF metallicRoughness layout: G = roughness, B = metallic
        (R left at 1.0 = no occlusion). Blender's exporter recognises the
        Separate Color -> Roughness/Metallic wiring and emits a single texture."""
        out = _new_image(name, res, alpha=False, non_color=True)
        n = res * res
        if np is not None:
            g = (_pixels(rough_img).reshape(n, 4)[:, 0] if rough_img is not None
                 else np.full(n, rough_const, dtype=np.float32))
            b = (_pixels(metal_img).reshape(n, 4)[:, 0] if metal_img is not None
                 else np.full(n, metal_const, dtype=np.float32))
            buf = np.empty((n, 4), dtype=np.float32)
            buf[:, 0] = 1.0
            buf[:, 1] = g
            buf[:, 2] = b
            buf[:, 3] = 1.0
            _set_pixels(out, buf.ravel())
            return out
        rp = _pixels(rough_img) if rough_img is not None else None
        mp = _pixels(metal_img) if metal_img is not None else None
        buf = [0.0] * (n * 4)
        for i in range(n):
            buf[i * 4] = 1.0
            buf[i * 4 + 1] = rp[i * 4] if rp else rough_const
            buf[i * 4 + 2] = mp[i * 4] if mp else metal_const
            buf[i * 4 + 3] = 1.0
        _set_pixels(out, buf)
        return out

    def _merge_alpha(color_img, alpha_img, res):
        """Move a baked alpha readout into the colour image's alpha channel."""
        n = res * res
        if np is not None:
            c = _pixels(color_img).reshape(n, 4)
            a = _pixels(alpha_img).reshape(n, 4)[:, 0]
            c[:, 3] = a
            _set_pixels(color_img, c.ravel())
            return
        c = _pixels(color_img)
        a = _pixels(alpha_img)
        for i in range(n):
            c[i * 4 + 3] = a[i * 4]
        _set_pixels(color_img, c)

    # Materials with no normal input bake perfectly flat, and a flat surface
    # under a moving sun reads as painted card — the single biggest "this is a
    # game asset from 2010" tell on paving, cast iron and canvas. Deriving a
    # normal from the baked albedo's luminance is the standard fix. It is only
    # applied where the albedo actually carries relief-like detail: a flat
    # painted fascia has nothing to derive from and would gain fake noise.
    DERIVE_NORMAL_MIN_DETAIL = 0.020   # std-dev of luminance, 0..1

    def _derive_normal(color_img, res, name, strength=1.6,
                       min_detail=DERIVE_NORMAL_MIN_DETAIL):
        """Tangent-space normal from albedo luminance, or None if too flat.

        Gradients use wrapped rolls so the derived map tiles as seamlessly as
        the albedo it came from.
        """
        if np is None:
            return None
        px = _pixels(color_img).reshape(res, res, 4)
        lum = (0.2126 * px[:, :, 0] + 0.7152 * px[:, :, 1] + 0.0722 * px[:, :, 2])
        detail = float(lum.std())
        if not math.isfinite(detail) or detail < min_detail:
            return None
        dx = (np.roll(lum, -1, axis=1) - np.roll(lum, 1, axis=1)) * 0.5
        dy = (np.roll(lum, -1, axis=0) - np.roll(lum, 1, axis=0)) * 0.5
        nx, ny = -dx * strength, -dy * strength
        nz = np.ones_like(nx)
        inv = 1.0 / np.sqrt(nx * nx + ny * ny + nz * nz)
        out = _new_image(name, res, alpha=False, non_color=True)
        buf = np.empty((res, res, 4), dtype=np.float32)
        buf[:, :, 0] = nx * inv * 0.5 + 0.5
        buf[:, :, 1] = ny * inv * 0.5 + 0.5
        buf[:, :, 2] = nz * inv * 0.5 + 0.5
        buf[:, :, 3] = 1.0
        _set_pixels(out, buf.ravel())
        return out

    def _radiance_stats(img, res):
        """(peak, floor, mean_rgb) of a float radiance bake, for emissive_plan.

        peak/floor are over the per-texel MAX CHANNEL: that is the quantity a
        single emissiveStrength has to cover, and it does not call a saturated
        red emitter "varying" merely because its blue channel is zero.
        """
        n = res * res
        px = _pixels(img)
        if np is not None:
            a = np.asarray(px, dtype=np.float32).reshape(n, 4)[:, :3]
            a = np.nan_to_num(a, nan=0.0, posinf=0.0, neginf=0.0)
            chan = a.max(axis=1)
            return (float(chan.max()), float(chan.min()),
                    [float(c) for c in a.mean(axis=0)])
        peak, floor = 0.0, float("inf")
        acc = [0.0, 0.0, 0.0]
        for i in range(n):
            rgb = [px[i * 4], px[i * 4 + 1], px[i * 4 + 2]]
            rgb = [c if math.isfinite(c) else 0.0 for c in rgb]
            for k in range(3):
                acc[k] += rgb[k]
            top = max(rgb)
            peak = max(peak, top)
            floor = min(floor, top)
        return (peak, 0.0 if floor == float("inf") else floor,
                [c / max(1, n) for c in acc])

    def _save(img, path, fmt):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        img.filepath_raw = path
        img.file_format = fmt
        img.save()
        return path

    # ---- the bake ---------------------------------------------------------------

    # kind -> filename stem. Format is chosen per map: JPEG for the purely
    # photographic channel (a 4x saving that no one can see), PNG for the data
    # channels, where JPEG ringing shows up as roughness banding and as visible
    # facets in a normal map, and PNG whenever alpha has to survive.
    _MAP_STEMS = {"baseColor": "basecolor", "metallicRoughness": "orm",
                  "normal": "normal", "emissive": "emissive"}
    # The emissive map is a MASK, not a photo: it is mostly black with hard
    # window edges, and JPEG ringing around those edges reads as a faint glow
    # smeared over the whole facade — a quieter version of the bug that made
    # buildings glow as a whole. It is also the cheapest map to keep lossless,
    # because large flat black regions are what PNG compresses best.
    _JPEG_KINDS = frozenset({"baseColor"})
    # Above this, PNG data maps stop being affordable: a 1024 px normal map is
    # ~1.5 MB as PNG and ~250 KB as high-quality JPEG, and 20 such materials is
    # the difference between a 15 MB and a 45 MB download. Below it, PNG is
    # cheap enough to keep the data channels lossless.
    _PNG_DATA_MAX_RES = 512
    # …except emissive, which stays PNG at any resolution: it is nearly all
    # black, so PNG is small anyway, and ringing there is emitted LIGHT.
    _ALWAYS_PNG = frozenset({"emissive"})

    def _fmt_for(kind, has_alpha, res=512):
        if has_alpha and kind == "baseColor":
            return "PNG", "png"          # alpha must survive
        if kind in _JPEG_KINDS:
            return "JPEG", "jpg"
        if kind in _ALWAYS_PNG:
            return "PNG", "png"
        return ("PNG", "png") if res <= _PNG_DATA_MAX_RES else ("JPEG", "jpg")

    def bake_material(src_mat, out_dir, res=512, context=None,
                      derive_normals=True):
        """Bake one material to `out_dir`. Returns a record:

            {"maps": {kind: abspath}, "factors": {...}, "constant": bool}

        Nothing is written for a material whose graph is entirely constant —
        the factors alone reproduce it exactly and cost no texture memory.
        """
        ctx = context or bpy.context
        bsdf = _principled(src_mat)
        if bsdf is None:
            return {"maps": {}, "factors": {}, "constant": True}

        base_s = _sock(bsdf, "Base Color")
        rough_s = _sock(bsdf, "Roughness")
        metal_s = _sock(bsdf, "Metallic")
        norm_s = _sock(bsdf, "Normal")
        alpha_s = _sock(bsdf, "Alpha")
        emc_s = _sock(bsdf, "Emission Color", "Emission")
        ems_s = _sock(bsdf, "Emission Strength")

        base_c = _const(base_s, [1.0, 1.0, 1.0, 1.0])
        rough_c = _const(rough_s, 0.8)
        metal_c = _const(metal_s, 0.0)
        alpha_c = _const(alpha_s, 1.0)
        emc_c = _const(emc_s, [0.0, 0.0, 0.0, 1.0])
        ems_c = _const(ems_s, 0.0)

        factors = {
            "baseColorFactor": [round(float(c), 5) for c in base_c[:3]] + [round(float(alpha_c), 5)],
            "roughnessFactor": round(float(rough_c), 5),
            "metallicFactor": round(float(metal_c), 5),
            "emissiveFactor": [round(float(c), 5) for c in emc_c[:3]],
            "emissiveStrength": round(float(ems_c), 5),
            "doubleSided": not bool(src_mat.use_backface_culling),
        }
        if _is_constant(bsdf):
            return {"maps": {}, "factors": factors, "constant": True}

        key = key_of(src_mat.name)
        tile = tile_for(key) if key else DEFAULT_TILE
        plane = make_bake_plane(tile, ctx)
        work = src_mat.copy()
        work.name = f"__cb_bake_{src_mat.name}"
        # Every temp copy below is made from `work`, so remapping it once covers
        # the colour/roughness/normal/emissive bakes alike.
        _remap_uv_to_metres(work, tile)
        plane.data.materials.append(work)

        maps, images = {}, []
        try:
            with _BakeContext(ctx.scene):
                def emit_bake(socket_name, img_name, non_color, alpha=False,
                              rewire=None, img_res=None, float_buffer=False):
                    """Bake one socket via the emission route; None if absent.

                    `rewire` replaces the default single-socket rewire — the
                    emissive map is colour x strength, not one socket.
                    """
                    tmp = work.copy()
                    tmp.name = f"__cb_bake_tmp_{img_name}"
                    plane.data.materials[0] = tmp
                    try:
                        ok = (rewire(tmp) if rewire is not None
                              else _emit_rewire(tmp, socket_name))
                        if not ok:
                            return None
                        img = _new_image(f"CB bake {img_name}",
                                         img_res or res, alpha=alpha,
                                         non_color=non_color,
                                         float_buffer=float_buffer)
                        _bake_into(plane, tmp, img, "EMIT", ctx)
                        return img
                    finally:
                        plane.data.materials[0] = work
                        bpy.data.materials.remove(tmp)

                color_img = emit_bake("Base Color", "color", False, alpha=True)
                if color_img is None:
                    return {"maps": {}, "factors": factors, "constant": True}
                images.append(color_img)

                has_alpha = False
                if alpha_s is not None and alpha_s.is_linked:
                    a_img = emit_bake("Alpha", "alpha", True)
                    if a_img is not None:
                        _merge_alpha(color_img, a_img, res)
                        images.append(a_img)
                        factors["alphaMode"] = "MASK"
                        factors["alphaCutoff"] = 0.5
                        has_alpha = True

                r_img = m_img = None
                if rough_s is not None and rough_s.is_linked:
                    r_img = emit_bake("Roughness", "rough", True)
                    images.append(r_img)
                if metal_s is not None and metal_s.is_linked:
                    m_img = emit_bake("Metallic", "metal", True)
                    images.append(m_img)
                orm_img = None
                if r_img is not None or m_img is not None:
                    orm_img = _pack_orm(r_img, m_img, res, "CB bake orm",
                                        rough_c, metal_c)
                    images.append(orm_img)

                n_img = None
                if norm_s is not None and norm_s.is_linked:
                    n_img = _new_image("CB bake normal", res, non_color=True)
                    _bake_into(plane, work, n_img, "NORMAL", ctx)
                    images.append(n_img)
                elif derive_normals and key not in UNIT_SPACE:
                    n_img = _derive_normal(color_img, res, "CB bake normal")
                    if n_img is not None:
                        images.append(n_img)
                        factors["normalDerived"] = True

                # Emission: bake the RADIANCE (colour x strength), never the
                # colour socket alone — see emissive_plan. The probe is a
                # throwaway float bake whose only job is to find the peak the
                # real bake has to be divided by; a byte buffer would clamp it
                # to 1.0 and a 12 W neon would come back as a 1 W one.
                e_img = None
                emissive = ((emc_s is not None and emc_s.is_linked)
                            or (ems_s is not None and ems_s.is_linked))
                if emissive:
                    probe = emit_bake(None, "emit probe", True,
                                      rewire=_emit_radiance_rewire,
                                      img_res=min(res, EMISSIVE_PROBE_RES),
                                      float_buffer=True)
                    plan = {"mode": "off", "factor": [0.0, 0.0, 0.0],
                            "strength": 0.0}
                    if probe is not None:
                        images.append(probe)
                        plan = emissive_plan(
                            *_radiance_stats(probe, probe.size[0]))
                    if plan["mode"] == "texture":
                        scale = 1.0 / max(plan["strength"], EMISSIVE_OFF)
                        e_img = emit_bake(None, "emit", False,
                                          rewire=lambda m: _emit_radiance_rewire(m, scale))
                        if e_img is None:      # rewire failed: emit nothing
                            plan = {"mode": "off", "factor": [0.0, 0.0, 0.0],
                                    "strength": 0.0}
                        else:
                            images.append(e_img)
                    factors["emissiveFactor"] = plan["factor"]
                    factors["emissiveStrength"] = plan["strength"]

                for kind, img in (("baseColor", color_img),
                                  ("metallicRoughness", orm_img),
                                  ("normal", n_img), ("emissive", e_img)):
                    if img is None:
                        continue
                    fmt, ext = _fmt_for(kind, has_alpha, res)
                    fname = f"{_MAP_STEMS[kind]}.{ext}"
                    _save(img, os.path.join(out_dir, fname), fmt)
                    maps[kind] = fname   # relative to out_dir — cache stays portable
        finally:
            for img in images:
                if img is not None and img.name in bpy.data.images:
                    bpy.data.images.remove(img)
            for slot_mat in list(plane.data.materials):
                if slot_mat and slot_mat.name.startswith("__cb_bake"):
                    bpy.data.materials.remove(slot_mat)
            me = plane.data
            bpy.data.objects.remove(plane, do_unlink=True)
            bpy.data.meshes.remove(me)

        return {"maps": maps, "factors": factors, "constant": False}

    # ---- glTF-safe material -----------------------------------------------------

    COLOR_ATTR = "Col"      # must match vertexcolor.COLOR_ATTR

    def game_material(name, record, tile, map_dir, vertex_color=False):
        """Rebuild a material so every exporter-visible input is an image or a
        constant — the ONLY shape Blender's glTF writer can round-trip.

        `map_dir` is the folder the record's (relative) map filenames live in.

        `vertex_color` multiplies a Color Attribute into base colour. That is
        not cosmetic: exporting with export_vertex_color='ACTIVE' writes
        COLOR_0 correctly only for the FIRST primitive of a multi-material
        mesh, and every merged CityBuilder object has 3-13 materials, so the
        facade palette silently vanished on all but one of them. Declaring the
        attribute in the material moves the exporter onto its 'MATERIAL' path,
        which resolves per primitive — and as a bonus the Blender viewport then
        shows the same variation the engine will.
        """
        mat = bpy.data.materials.get(name)
        if mat is None:
            mat = bpy.data.materials.new(name)
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out = nt.nodes.new("ShaderNodeOutputMaterial")
        out.location = (600, 0)
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.location = (260, 0)
        nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

        f = record.get("factors") or {}
        base = f.get("baseColorFactor") or [1, 1, 1, 1]
        _s = _sock(bsdf, "Base Color")
        if _s is not None:
            _s.default_value = (base[0], base[1], base[2], 1.0)
        for socket, value in (("Roughness", f.get("roughnessFactor", 0.8)),
                              ("Metallic", f.get("metallicFactor", 0.0)),
                              ("Alpha", base[3] if len(base) > 3 else 1.0)):
            s = _sock(bsdf, socket)
            if s is not None:
                s.default_value = value
        ec = f.get("emissiveFactor") or [0.0, 0.0, 0.0]
        es = _sock(bsdf, "Emission Strength")
        emc = _sock(bsdf, "Emission Color", "Emission")
        if emc is not None:
            emc.default_value = (ec[0], ec[1], ec[2], 1.0)
        if es is not None:
            es.default_value = f.get("emissiveStrength", 0.0)
        mat.use_backface_culling = not f.get("doubleSided", True)

        def vcol_node(y=560):
            n = nt.nodes.new("ShaderNodeVertexColor")
            n.layer_name = COLOR_ATTR
            n.location = (-520, y)
            return n

        def multiply_vcol(source_socket, y=560):
            """source x COLOR_0 — the pattern the exporter reads as
            baseColorTexture + COLOR_0 rather than as an unsupported chain."""
            mix = nt.nodes.new("ShaderNodeMix")
            mix.data_type = "RGBA"
            mix.blend_type = "MULTIPLY"
            mix.location = (-40, y - 120)
            _in_id(mix, "Factor_Float").default_value = 1.0
            nt.links.new(source_socket, _in_id(mix, "A_Color"))
            nt.links.new(vcol_node(y).outputs["Color"], _in_id(mix, "B_Color"))
            return _out_id(mix, "Result_Color")

        maps = record.get("maps") or {}
        if not maps:
            if vertex_color:
                # A constant material still wants the per-face field: feed the
                # factor through the same multiply so flat surfaces vary too.
                rgb = nt.nodes.new("ShaderNodeRGB")
                rgb.location = (-520, 300)
                rgb.outputs[0].default_value = (base[0], base[1], base[2], 1.0)
                nt.links.new(multiply_vcol(rgb.outputs[0], 300),
                             bsdf.inputs["Base Color"])
            return mat

        # one shared UV -> Mapping chain; the exporter turns the Mapping scale
        # into KHR_texture_transform, which glTFast and three.js both honour
        vector = None
        su, sv, ou, ov = mapping_for(tile)
        if (su, sv, ou, ov) != (1.0, 1.0, 0.0, 0.0):
            tc = nt.nodes.new("ShaderNodeTexCoord")
            tc.location = (-1000, 0)
            mp = nt.nodes.new("ShaderNodeMapping")
            mp.location = (-800, 0)
            mp.inputs["Scale"].default_value = (su, sv, 1.0)
            mp.inputs["Location"].default_value = (ou, ov, 0.0)
            nt.links.new(tc.outputs["UV"], mp.inputs["Vector"])
            vector = mp.outputs["Vector"]

        def img_node(fname, non_color, y):
            path = fname if os.path.isabs(fname) else os.path.join(map_dir, fname)
            img = bpy.data.images.load(path, check_existing=True)
            img.colorspace_settings.name = "Non-Color" if non_color else "sRGB"
            n = nt.nodes.new("ShaderNodeTexImage")
            n.image = img
            n.extension = "REPEAT"
            n.location = (-520, y)
            if vector is not None:
                nt.links.new(vector, n.inputs["Vector"])
            return n

        if "baseColor" in maps:
            n = img_node(maps["baseColor"], False, 300)
            col = n.outputs["Color"]
            if vertex_color:
                col = multiply_vcol(col, 300)
            nt.links.new(col, bsdf.inputs["Base Color"])
            a = _sock(bsdf, "Alpha")
            if f.get("alphaMode") == "MASK" and a is not None:
                # A bare Alpha link exports as alphaMode BLEND, which for
                # foliage means depth sorting and heavy overdraw. Thresholding
                # through a Math node is the pattern the glTF exporter reads as
                # MASK + alphaCutoff — one draw, no sorting, correct in-engine.
                cut = nt.nodes.new("ShaderNodeMath")
                cut.operation = "GREATER_THAN"
                cut.location = (-40, 300)
                cut.inputs[1].default_value = f.get("alphaCutoff", 0.5)
                nt.links.new(n.outputs["Alpha"], cut.inputs[0])
                nt.links.new(cut.outputs[0], a)
        if "metallicRoughness" in maps:
            n = img_node(maps["metallicRoughness"], True, 0)
            sep = nt.nodes.new("ShaderNodeSeparateColor")
            sep.location = (-260, 0)
            nt.links.new(n.outputs["Color"], sep.inputs["Color"])
            r = _sock(bsdf, "Roughness")
            m = _sock(bsdf, "Metallic")
            if r is not None:
                nt.links.new(sep.outputs["Green"], r)
            if m is not None:
                nt.links.new(sep.outputs["Blue"], m)
        if "normal" in maps:
            n = img_node(maps["normal"], True, -300)
            nm = nt.nodes.new("ShaderNodeNormalMap")
            nm.location = (-260, -300)
            nt.links.new(n.outputs["Color"], nm.inputs["Color"])
            s = _sock(bsdf, "Normal")
            if s is not None:
                nt.links.new(nm.outputs["Normal"], s)
        if "emissive" in maps:
            # The map already IS radiance/peak, so the colour factor must stay
            # neutral: tinting it by the glow colour a second time is how the
            # facade ended up emitting #ffd9a0 squared. The strength carries
            # the peak the bake divided out (bake_material sets it), and only a
            # record with no strength at all falls back to 1.0.
            n = img_node(maps["emissive"], False, -600)
            if emc is not None:
                emc.default_value = (1.0, 1.0, 1.0, 1.0)
                nt.links.new(n.outputs["Color"], emc)
            if es is not None and es.default_value <= 0.0:
                es.default_value = 1.0
        return mat

    # ---- driving the whole library ----------------------------------------------

    def collect_materials(objects):
        """{name: material} actually used by these objects — never bake the
        whole datablock list, half of it is unused variants."""
        out = {}
        for obj in objects:
            for slot in getattr(obj, "material_slots", []):
                if slot.material is not None:
                    out[slot.material.name] = slot.material
        return out

    def bake_scene(objects, cache_root, px_per_m=256, context=None,
                   progress=None, force=False, derive_normals=True,
                   vertex_color=False, max_res=MAX_RES, unit_res=512,
                   ceilings=None):
        """Bake every material these objects use; return (mapping, entries).

        mapping: {source material name: glTF-safe material}
        entries: manifest records
        Resolution is DERIVED per material from `px_per_m` and the material's
        tile, so sharpness is uniform across the city instead of depending on
        how large a tile happens to be (see resolution_for).

        Cached bakes are reused, so a second export of the same look is
        essentially free.
        """
        ctx = context or bpy.context
        try:
            from . import matlib
        except ImportError:
            import matlib
        mats = collect_materials(objects)
        mapping, entries = {}, []
        total = max(1, len(mats))
        for i, (name, mat) in enumerate(sorted(mats.items())):
            if progress:
                progress(100.0 * i / total, f"baking {name}")
            key = key_of(name)
            tile = tile_for(key) if key else DEFAULT_TILE
            # Density target first, then the per-role ceiling. Without the
            # ceiling a facade tile lands at 2048 px and the city resides as
            # ~1.1 GB of texture VRAM — see ROLE_CEILINGS.
            role = role_of(key)
            cap = min(max_res, ceiling_for(key, ceilings))
            res = resolution_for(tile, px_per_m, max_res=cap,
                                 unit_res=min(unit_res, cap))
            stamp = mat.get("cb_look") or matlib.look_key()
            out_dir = cache_dir_for(cache_root, name, stamp, res)
            rec_path = os.path.join(out_dir, "record.json")
            record = None
            if not force and os.path.isfile(rec_path):
                try:
                    with open(rec_path, encoding="utf-8") as f:
                        record = json.load(f)
                    if any(not os.path.isfile(os.path.join(out_dir, p)) for p in
                           (record.get("maps") or {}).values()):
                        record = None      # cache dir was pruned — rebake
                except Exception:
                    record = None
            if record is None:
                record = bake_material(mat, out_dir, res=res, context=ctx,
                                       derive_normals=derive_normals)
                os.makedirs(out_dir, exist_ok=True)
                with open(rec_path, "w", encoding="utf-8") as f:
                    json.dump(record, f, indent=2)

            base_name = GAME_PREFIX + (_slug(key) if key else _slug(name))
            game_name = base_name
            if any(m.name == game_name for m in mapping.values()):
                game_name = GAME_PREFIX + _slug(name)   # tinted variant
            mapping[name] = game_material(game_name, record, tile, out_dir,
                                          vertex_color=vertex_color)
            maps_out = dict(record.get("maps") or {})
            entries.append({
                "material": game_name,
                "source": name,
                "key": key,
                "role": role,
                "tile": list(tile) if tile else None,
                "resolution": res,
                "resolutionCeiling": cap,
                "px_per_m": (round(density_of(tile, res), 1)
                             if tile else None),
                "maps": maps_out,
                "vramBytes": vram_bytes(res, len(maps_out)),
                "dir": os.path.relpath(out_dir, cache_root).replace("\\", "/"),
                "factors": record.get("factors") or {},
            })
        if progress:
            progress(100.0, "bake complete")
        return mapping, entries

    # ---- swap / restore around the export ---------------------------------------

    def swap_materials(objects, mapping):
        """Point every slot at its baked twin. Returns a restore token."""
        token = []
        for obj in objects:
            for i, slot in enumerate(getattr(obj, "material_slots", [])):
                src = slot.material
                if src is not None and src.name in mapping:
                    token.append((obj, i, src))
                    slot.material = mapping[src.name]
        return token

    def restore_materials(token):
        for obj, i, mat in token:
            try:
                obj.material_slots[i].material = mat
            except (IndexError, ReferenceError):
                pass

    # ---- UV guarantee -----------------------------------------------------------

    def ensure_uvs(objects, name="UVMap"):
        """Give every mesh a metre-scale UV set, box-projected where missing.

        Measured on a Prague quick build, six primitives (bus stops, give-way
        signs, lamp posts) reached the exporter with no TEXCOORD_0 at all: any
        texture on them samples a single texel and renders as flat colour. A
        dominant-axis box projection in world metres is the right fallback here
        because every other UV in this add-on is already metres, so the baked
        tiles land at the same physical scale on props as on buildings.
        """
        fixed = []
        for obj in objects:
            me = getattr(obj, "data", None)
            if me is None or not hasattr(me, "polygons"):
                continue
            if me.uv_layers:
                continue
            uvl = me.uv_layers.new(name=name)
            verts = me.vertices
            for poly in me.polygons:
                nx, ny, nz = (abs(c) for c in poly.normal)
                for li in poly.loop_indices:
                    co = verts[me.loops[li].vertex_index].co
                    if nz >= nx and nz >= ny:
                        uv = (co.x, co.y)
                    elif nx >= ny:
                        uv = (co.y, co.z)
                    else:
                        uv = (co.x, co.z)
                    uvl.data[li].uv = uv
            fixed.append(obj.name)
        return fixed


# ---- self-test (pure python3 — no bpy needed) ------------------------------------

if __name__ == "__main__":
    # key parsing
    assert key_of("CB asphalt") == "asphalt"
    assert key_of("CB asphalt T") == "asphalt"
    assert key_of("CB landmark_steel #c0362c") == "landmark_steel"
    assert key_of("CB building_wall_brick T") == "building_wall_brick"
    assert key_of("Material") is None
    assert key_of("") is None

    # tiles
    assert tile_for("asphalt") == (0.0, 4.0, 0.0, 4.0)
    assert tile_for("poster_a") is None                     # unit space
    assert tile_for("not_a_real_key") == DEFAULT_TILE
    for k, t in TILES.items():
        u0, u1, v0, v1 = t
        assert u1 > u0 and v1 > v0, k
        assert all(math.isfinite(c) for c in t), k

    # tile periods must be whole multiples of the pattern they carry
    assert abs(TILES["sidewalk"][1] / 1.2 - 2) < 1e-9      # 1.2 m slab rows
    assert abs(TILES["paver"][1] / 0.45 - 4) < 1e-9        # 0.45 m courses
    assert abs(TILES["roof_tile"][1] / 0.35 - 4) < 1e-9    # 0.35 m courses
    assert abs(TILES["building_wall"][1] / 2.6 - 2) < 1e-9  # 2.6 m columns
    assert abs(TILES["building_wall"][3] / 3.2 - 2) < 1e-9  # 3.2 m floors
    assert abs(TILES["awning"][1] / 0.28 - 6) < 1e-9       # 0.28 m stripes

    # ---- texel density -----------------------------------------------------
    # The bug this replaces: a fixed 512 px bake made sharpness a function of
    # tile size, so grass resolved 85 px/m and read blurry in-engine while a
    # 1 m manhole got 512 px/m. Density is now the invariant, not resolution.
    assert _nearest_pow2(1229) == 1024      # round to NEAREST, not up
    assert _nearest_pow2(1500) == 2048
    assert _nearest_pow2(1) == MIN_RES and _nearest_pow2(99999) == MAX_RES
    assert _nearest_pow2(512) == 512
    for v in (100, 700, 1300, 5000):
        r = _nearest_pow2(v)
        assert r & (r - 1) == 0, r          # genuinely a power of two

    assert resolution_for(None, 256, unit_res=512) == 512   # unit space
    assert resolution_for((0, 4, 0, 4), 256) == 1024
    assert resolution_for((0, 4, 0, 4), 128) == 512
    assert resolution_for((0, 1, 0, 1), 256) == 256
    # anisotropic tiles are budgeted on their LONGEST side
    assert resolution_for((0, 1, 0, 8), 256) == resolution_for((0, 8, 0, 8), 256)
    # an oversized tile degrades in density, never in shippability
    assert resolution_for((0, 100, 0, 100), 384) == MAX_RES

    assert density_of(None, 512) is None
    assert abs(density_of((0, 4, 0, 4), 1024) - 256.0) < 1e-9

    # EVERY material must clear a floor a driver camera can live with. Grass,
    # terrain, asphalt and the facades all failed this before the retune.
    FLOOR = 120.0
    for key in list(TILES) + ["__unlisted__"]:
        tile = TILES.get(key, DEFAULT_TILE)
        d = density_of(tile, resolution_for(tile, DENSITY_PRESETS["MED"]))
        assert d >= FLOOR, f"{key}: {d:.0f} px/m is below the {FLOOR:.0f} floor"
    # the surfaces reported blurry in-engine are now comfortably above it
    for key in ("grass", "forest_floor", "terrain", "asphalt", "sidewalk",
                "building_wall"):
        tile = TILES[key]
        d = density_of(tile, resolution_for(tile, DENSITY_PRESETS["MED"]))
        assert d >= 170.0, f"{key} still soft at {d:.0f} px/m"
    # a higher preset must never be less sharp than a lower one
    for key in TILES:
        tile = TILES[key]
        ds = [density_of(tile, resolution_for(tile, DENSITY_PRESETS[pre]))
              for pre in ("LOW", "MED", "HIGH")]
        assert ds[0] <= ds[1] <= ds[2], (key, ds)

    # mapping maths: a metre coordinate must land where the bake put it
    for tile in (TILES["asphalt"], TILES["building_wall"], (-6.0, 6.0, 0.0, 8.0)):
        su, sv, ou, ov = mapping_for(tile)
        u0, u1, v0, v1 = tile
        for u in (u0, (u0 + u1) / 2, u1):
            assert abs((u * su + ou) - (u - u0) / (u1 - u0)) < 1e-9
        for v in (v0, (v0 + v1) / 2, v1):
            assert abs((v * sv + ov) - (v - v0) / (v1 - v0)) < 1e-9
    assert mapping_for(None) == (1.0, 1.0, 0.0, 0.0)

    # cache paths: distinct look stamps must not collide
    a = cache_dir_for("/c", "CB asphalt T", "macro1.000|wear1.000|wetness0.000", 512)
    b = cache_dir_for("/c", "CB asphalt T", "macro1.000|wear1.000|wetness0.800", 512)
    assert a != b and "512" in a and "CB_asphalt_T" in a.replace("\\", "/")
    assert cache_dir_for("/c", "CB x", "s", 512) != cache_dir_for("/c", "CB x", "s", 1024)
    # the bake format is in the path, so a v1 cache (whole-tile emissive) is
    # stepped over rather than reused
    assert f"v{BAKE_FORMAT}" in a.replace("\\", "/").split("/")

    # ---- emissive normalisation (the whole-building night glow) --------------
    # A lit-window facade: mask off over most of the tile, 2.0 W x #ffd9a0 in
    # the ~18% of window cells that are lit. It MUST come out as a texture with
    # a neutral factor — a constant here is the bug (every texel emits).
    glow = (1.0, 0.851, 0.627)      # #ffd9a0
    peak = 2.0 * glow[0]
    wall = emissive_plan(peak, 0.0, [c * peak * 0.05 for c in glow])
    assert wall["mode"] == "texture", wall
    assert wall["factor"] == [1.0, 1.0, 1.0] and abs(wall["strength"] - 2.0) < 1e-6

    # A genuinely uniform emitter (neon at 12 W) needs no texture at all, and
    # the factor must carry its hue with the strength peeled off.
    neon = [c * 12.0 for c in (1.0, 0.467, 0.753)]
    flat = emissive_plan(12.0, 12.0, neon)
    assert flat["mode"] == "constant" and abs(flat["strength"] - 12.0) < 1e-6
    assert abs(flat["factor"][0] - 1.0) < 1e-4 and abs(flat["factor"][1] - 0.467) < 1e-3
    # round-tripping factor x strength reproduces the radiance it came from
    for got, want in zip(flat["factor"], neon):
        assert abs(got * flat["strength"] - want) < 1e-2, (got, want)

    # A mask that never fires on this tile writes no map and no factor: an
    # all-black emissive texture costs VRAM to say nothing.
    assert emissive_plan(0.0, 0.0, [0.0, 0.0, 0.0])["mode"] == "off"
    assert emissive_plan(EMISSIVE_OFF, 0.0, [0, 0, 0])["strength"] == 0.0
    # a masked emitter is never rounded up to "constant", however dim
    assert emissive_plan(0.02, 0.0, [0.01, 0.01, 0.01])["mode"] == "texture"
    # ...and a barely-varying one is not given a texture it does not need
    assert emissive_plan(1.0, 0.995, [1.0, 1.0, 1.0])["mode"] == "constant"
    # nothing the plan emits can exceed the 0..1 a glTF factor allows
    for _p in (emissive_plan(3.0, 3.0, [3.0, 1.5, 0.0]), wall, flat):
        assert all(0.0 <= c <= 1.0 for c in _p["factor"]), _p

    # manifest shape
    doc = build_textures_manifest([
        {"material": "cb_asphalt", "source": "CB asphalt T", "key": "asphalt",
         "tile": [0, 4, 0, 4], "resolution": 1024, "px_per_m": 256.0,
         "maps": {"baseColor": "basecolor.jpg"},
         "dir": "bake/r1024/x/CB_asphalt_T", "factors": {}},
        {"material": "cb_curb", "source": "CB curb T", "key": "curb",
         "tile": [0, 4, 0, 4], "resolution": 1024, "px_per_m": 256.0,
         "maps": {}, "dir": "d", "factors": {}},
    ], 256)
    assert doc["manifestVersion"] == 1 and doc["pxPerMetre"] == 256
    assert doc["resolutions"] == [1024]
    assert [m["material"] for m in doc["materials"]] == ["cb_asphalt", "cb_curb"]
    assert json.loads(json.dumps(doc))  # serialisable

    assert _slug("CB asphalt #ff0000") == "CB_asphalt__ff0000"

    # ---- per-role ceilings (§W3.2) ------------------------------------------
    assert role_of("asphalt") == "road"
    assert role_of("building_wall") == "facade"
    assert role_of("roof_tile") == "facade"
    assert role_of("grass") == "ground"
    assert role_of("manhole") == "decal"
    assert role_of("leaf_card") == "prop"
    assert role_of(None) == "default"
    # tinted / derived variants inherit from their leading token instead of
    # silently falling to "default" and baking at full size
    assert role_of("building_wall brick") == "facade"
    assert role_of("asphalt worn") == "road"

    assert ceiling_for("building_wall") == 1024
    assert ceiling_for("manhole") == 512
    assert ceiling_for("nonsense_material") == ROLE_CEILINGS["default"]

    # The ceiling must actually bite where it matters: the facade tile is
    # 5.2 x 6.4 m, which at MED (256 px/m) wants 1638 px -> 2048 uncapped.
    facade = TILES["building_wall"]
    assert resolution_for(facade, DENSITY_PRESETS["MED"]) == 2048
    capped = resolution_for(facade, DENSITY_PRESETS["MED"],
                            max_res=ceiling_for("building_wall"))
    assert capped == 1024, capped
    # a 1 m manhole reaches its density target well under the ceiling
    assert resolution_for(TILES["manhole"], DENSITY_PRESETS["MED"],
                          max_res=ceiling_for("manhole")) == 256

    # No ceiling may starve a surface below MIN_ACCEPTABLE_PX_PER_M at MED. This
    # is the guard that caught the first attempt: a 256 px decal ceiling left the
    # 3 x 3 m road_patch at 85 px/m — on the road, which is the product.
    for _k, _t in TILES.items():
        _d = density_of(_t, resolution_for(_t, DENSITY_PRESETS["MED"],
                                           max_res=ceiling_for(_k)))
        assert _d is None or _d >= MIN_ACCEPTABLE_PX_PER_M, (_k, _d)

    # VRAM accounting: 4 B/px RGBA + full mip chain, 1 B/px once KTX2-encoded
    assert vram_bytes(1024, 1) == int(1024 * 1024 * 4 * 4 / 3)
    # scales with map count (int() truncation makes this ±1 byte, not exact)
    assert abs(vram_bytes(1024, 3) - 3 * vram_bytes(1024, 1)) <= 2
    assert vram_bytes(1024, 3, ktx2=True) == vram_bytes(1024, 3) // 4
    # the measured shape of the problem: ~70 materials x 3 maps at 1024 is ~1.1 GB
    assert 0.9e9 < 70 * vram_bytes(1024, 3) < 1.3e9

    # capping facades from 2048 to 1024 is a 4x saving on the worst offenders
    assert vram_bytes(2048, 3) == 4 * vram_bytes(1024, 3)

    # ---- manifest carries the VRAM verdict ----------------------------------
    doc2 = build_textures_manifest([
        {"material": "cb_wall", "source": "CB building_wall T",
         "key": "building_wall", "role": "facade", "tile": [0, 5.2, 0, 6.4],
         "resolution": 1024, "resolutionCeiling": 1024, "px_per_m": 160.0,
         "maps": {"baseColor": "basecolor.jpg", "normal": "normal.png",
                  "metallicRoughness": "orm.png"},
         "vramBytes": vram_bytes(1024, 3), "dir": "d", "factors": {}},
    ], 256)
    assert doc2["roleCeilings"]["facade"] == 1024
    assert doc2["vram"]["residentMB"] == round(vram_bytes(1024, 3) / 1e6, 1)
    assert doc2["vram"]["residentMBIfKtx2"] < doc2["vram"]["residentMB"]
    assert doc2["vram"]["budgetMB"] == 192
    assert json.loads(json.dumps(doc2))

    worst = min((density_of(t, resolution_for(t, DENSITY_PRESETS["MED"])), k)
                for k, t in TILES.items())
    capped_worst = min(
        (density_of(t, resolution_for(t, DENSITY_PRESETS["MED"],
                                     max_res=ceiling_for(k))), k)
        for k, t in TILES.items())
    print(f"bakelib self-test: ALL ASSERTIONS PASSED "
          f"({len(TILES)} tiles, {len(UNIT_SPACE)} unit-space materials; "
          f"softest at MED = {worst[1]} {worst[0]:.0f} px/m, "
          f"with role ceilings = {capped_worst[1]} {capped_worst[0]:.0f} px/m)")
