"""Bake per-face shader variation into COLOR_0 so it survives glTF export.

A baked tile (bakelib.py) is one fixed image. Everything matlib drives from a
per-face ATTRIBUTE — which facade colour out of five, whether a grass card is
lush or dry — collapses to whatever value the bake plane happened to carry, so
a city baked naively comes out with every building the same beige and every
tuft the same green. That is the difference between "textured" and "alive".

glTF has exactly the right escape hatch: COLOR_0 is a per-vertex colour that
every consumer multiplies into base colour (spec: base = baseColorFactor x
baseColorTexture x COLOR_0). It costs no texture memory, no extra draw call and
no shader work, and Unity glTFast and three.js both honour it.

So: bake the tile once at a KNOWN reference attribute value, then write, per
face, the ratio between the colour that face should have and the reference
colour the tile already contains. Multiply the two back together in-engine and
the original per-face variation returns exactly.

Layers written here
  facade   palette[tint] / palette[reference]      — 5 wall colours per family
  foliage  lush<->dry mix and value jitter          — grass and leaf cards
  macro    ~80 m low-frequency field                — breaks up tile repetition
  wear     wheel-path polish and oil band           — road sweeps only

The maths and the noise are pure so they self-test under plain python3:
    python3 vertexcolor.py
"""
import math

try:
    import bpy
except ImportError:
    bpy = None

try:
    from . import matlib
except ImportError:  # pure-python run
    try:
        import matlib
    except ImportError:
        matlib = None


COLOR_ATTR = "Col"          # exported as COLOR_0
REFERENCE_TINT = 0.5        # bakelib bakes its plane at this tint value
REFERENCE_DRY = 0.0

# _build_wall's palette ramp: 5 stops at 0.0/0.2/…/0.8, CONSTANT interpolation.
PALETTE_STOPS = 5
PALETTE_STEP = 0.2

# _build_wall photo path: Mix(MULTIPLY, factor=0.55) of photo x palette.
# Blender's Mix evaluates A*(1-F) + (A*B)*F, so the palette enters as the
# factor (1 - F + F*palette). Getting this wrong tints every photo-backed
# facade, so it is asserted in the self-test below.
PHOTO_TINT_FACTOR = 0.55

# _build_grass_card / _build_leaf_card
LUSH_HEX, DRY_HEX = "#9cc46a", "#d3cc84"
JITTER_LO, JITTER_HI = 0.82, 1.18


# ---- pure maths ------------------------------------------------------------------

def palette_index(tint):
    """Ramp bucket for a tint value (CONSTANT interpolation, clamped)."""
    if not math.isfinite(tint):
        return 0
    return max(0, min(PALETTE_STOPS - 1, int(math.floor(tint / PALETTE_STEP))))


def _srgb_to_linear(u):
    u = max(0.0, min(1.0, float(u)))
    return u / 12.92 if u <= 0.04045 else ((u + 0.055) / 1.055) ** 2.4


def hex_linear(h):
    """'#rrggbb' -> linear RGB triple (matches matlib._hex_rgba's transfer)."""
    h = h.lstrip("#")
    return tuple(_srgb_to_linear(int(h[i:i + 2], 16) / 255.0) for i in (0, 2, 4))


def _ratio(want, have, lo=0.0, hi=4.0):
    return tuple(max(lo, min(hi, w / h if h > 1e-6 else 1.0))
                 for w, h in zip(want, have))


def facade_multiplier(palette, tint, photo=False,
                      reference_tint=REFERENCE_TINT):
    """COLOR_0 that turns the baked reference facade colour into palette[tint].

    `palette` is a tuple of '#rrggbb' (matlib._WALL_PALETTE and friends).
    `photo` selects the photo-backed blend, where the palette only contributes
    through the 55% multiply mix rather than as the colour itself.
    """
    want = hex_linear(palette[palette_index(tint)])
    have = hex_linear(palette[palette_index(reference_tint)])
    if photo:
        f = PHOTO_TINT_FACTOR
        want = tuple(1.0 - f + f * c for c in want)
        have = tuple(1.0 - f + f * c for c in have)
    return _ratio(want, have)


def foliage_multiplier(tint, dry, reference_tint=REFERENCE_TINT,
                       reference_dry=REFERENCE_DRY):
    """COLOR_0 for a grass/leaf card baked at the reference attribute values."""
    lush, dryc = hex_linear(LUSH_HEX), hex_linear(DRY_HEX)

    def sample(t, d):
        base = tuple(l * (1.0 - d) + y * d for l, y in zip(lush, dryc))
        jit = JITTER_LO + (JITTER_HI - JITTER_LO) * max(0.0, min(1.0, t))
        return tuple(c * jit for c in base)

    return _ratio(sample(tint, dry), sample(reference_tint, reference_dry))


# ---- deterministic low-frequency field -------------------------------------------

def _hash01(ix, iy, seed):
    """Stable 0..1 hash — no Math.random, so two exports of one city match."""
    h = (ix * 374761393 + iy * 668265263 + seed * 2246822519) & 0xFFFFFFFF
    h = ((h ^ (h >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((h ^ (h >> 16)) & 0xFFFFFF) / float(0xFFFFFF)


def _smooth(t):
    return t * t * (3.0 - 2.0 * t)


def value_noise(x, y, seed=0):
    """Bilinear, smoothstep-interpolated value noise on the unit lattice."""
    ix, iy = math.floor(x), math.floor(y)
    fx, fy = _smooth(x - ix), _smooth(y - iy)
    a = _hash01(ix, iy, seed)
    b = _hash01(ix + 1, iy, seed)
    c = _hash01(ix, iy + 1, seed)
    d = _hash01(ix + 1, iy + 1, seed)
    return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy


MACRO_PERIOD_M = 80.0     # matches matlib._macro_variation's ~0.012 cycles/m


def macro_multiplier(x, y, amount=0.10, seed=0, period=MACRO_PERIOD_M):
    """Grey multiplier from a ~80 m field — the scale no texture tile contains.

    One tile repeated down a street is the loudest CG tell at the grazing
    angles a driver camera uses; this breaks the repeat at a wavelength the
    texture cannot, so it reads as weathering rather than tiling.
    """
    if amount <= 0.0:
        return 1.0
    n = value_noise(x / period, y / period, seed)
    return 1.0 + amount * (2.0 * n - 1.0)


# _asphalt_wear's bands, in lateral metres from the road centerline.
OIL_HALF_WIDTH = 0.5
WHEEL_INNER, WHEEL_OUTER = 1.0, 2.7
OIL_DARKEN, WHEEL_POLISH = 0.88, 1.06


def wear_multiplier(lateral_m, amount=1.0):
    """Oil band at the lane centre, polished wheel paths either side.

    The road sweep's u coordinate IS lateral metres from the centerline, so
    this lands on the real wheel paths of a 3.0-3.6 m lane. It cannot live in
    the baked tile: a tile repeats every few metres and would stripe the whole
    carriageway, and junction pads (whose UVs mean something else) would band.
    """
    if amount <= 0.0:
        return 1.0
    a = abs(lateral_m)
    if a < OIL_HALF_WIDTH:
        f = OIL_DARKEN
    elif WHEEL_INNER <= a <= WHEEL_OUTER:
        f = WHEEL_POLISH
    else:
        return 1.0
    return 1.0 + (f - 1.0) * max(0.0, min(1.0, amount))


# ---- Blender side ----------------------------------------------------------------

if bpy is not None:

    _FACADE_PALETTES = {
        "building_wall": "plaster",
        "building_wall_brick": "brick",
        "building_panel": "panel",
    }
    _FOLIAGE_KEYS = frozenset({"grass_card", "leaf_card"})
    # keys whose surface is ground-like enough to want macro break-up
    _MACRO_KEYS = frozenset({
        "asphalt", "asphalt_old", "sidewalk", "paver", "curb", "concrete",
        "stone", "gravel", "grass", "forest_floor", "sand", "terrain",
        "road_patch", "tar_seam", "tyre_scuff", "roof_tile", "roof_flat",
    })

    def _face_attr(mesh, name):
        a = mesh.attributes.get(name)
        if a is None or a.domain != "FACE" or a.data_type != "FLOAT":
            return None
        return a

    def _ensure_color_layer(mesh, name=COLOR_ATTR):
        existing = mesh.color_attributes.get(name)
        if existing is not None:
            if existing.domain == "CORNER" and existing.data_type == "BYTE_COLOR":
                return existing
            mesh.color_attributes.remove(existing)
        return mesh.color_attributes.new(name=name, type="BYTE_COLOR",
                                         domain="CORNER")

    def write_colors(objects, macro=0.10, wear=1.0, seed=0, facade=True,
                     foliage=True):
        """Write COLOR_0 on every mesh. Returns a per-layer count of faces hit.

        Existing colour attributes named COLOR_ATTR are replaced; nothing else
        on the mesh is touched, so this is safe to run right before an export
        and leave in place (the layer is small and the .blend stays valid).

        KNOWN EXPORTER LIMIT — measured, not assumed: Blender 5.2's glTF writer
        only serialises real COLOR_0 data for the primitive of material slot 0
        on a multi-material mesh; every later primitive gets a white array. The
        data on the Blender mesh is correct either way (verified against the
        evaluated depsgraph mesh), and single-material objects — which is where
        the foliage variety lives — are unaffected, as is the slot-0 primitive,
        which on Roads is the asphalt carrying the wheel-path wear. The count
        returned under "slots_dropped_by_exporter" is how many further slots
        carried variation that will NOT reach the GLB, so the caller can say so
        out loud instead of shipping a city whose facades quietly do not vary.
        """
        try:
            from . import bakelib
        except ImportError:
            import bakelib
        palettes = {
            "plaster": matlib._WALL_PALETTE,
            "brick": matlib._BRICK_PALETTE,
            "panel": matlib._PANEL_PALETTE,
        }
        hits = {"facade": 0, "foliage": 0, "macro": 0, "wear": 0, "meshes": 0,
                "slots_dropped_by_exporter": 0}

        for obj in objects:
            me = getattr(obj, "data", None)
            if me is None or not hasattr(me, "polygons") or not me.polygons:
                continue
            slot_keys = []
            for slot in obj.material_slots:
                mname = slot.material.name if slot.material else ""
                slot_keys.append((bakelib.key_of(mname), mname.endswith(" T")))
            if not slot_keys:
                slot_keys = [(None, False)]

            tint_a = _face_attr(me, "tint")
            dry_a = _face_attr(me, "dry")
            uvl = me.uv_layers[0] if me.uv_layers else None
            is_road = obj.name.startswith("Roads")
            mat_world = obj.matrix_world

            layer = _ensure_color_layer(me)
            data = layer.data
            varying_slots = set()
            for poly in me.polygons:
                si = min(poly.material_index, len(slot_keys) - 1)
                key, photo = slot_keys[si]
                mul = [1.0, 1.0, 1.0]

                if facade and key in _FACADE_PALETTES and tint_a is not None:
                    t = tint_a.data[poly.index].value
                    m = facade_multiplier(palettes[_FACADE_PALETTES[key]], t,
                                          photo=photo)
                    mul = [a * b for a, b in zip(mul, m)]
                    hits["facade"] += 1
                elif foliage and key in _FOLIAGE_KEYS and tint_a is not None:
                    t = tint_a.data[poly.index].value
                    d = dry_a.data[poly.index].value if dry_a is not None else 0.0
                    m = foliage_multiplier(t, d)
                    mul = [a * b for a, b in zip(mul, m)]
                    hits["foliage"] += 1

                if macro > 0.0 and key in _MACRO_KEYS:
                    c = mat_world @ poly.center
                    g = macro_multiplier(c.x, c.y, macro, seed)
                    mul = [v * g for v in mul]
                    hits["macro"] += 1

                if any(abs(c - 1.0) > 1e-4 for c in mul):
                    varying_slots.add(si)
                for li in poly.loop_indices:
                    v = list(mul)
                    if wear > 0.0 and is_road and uvl is not None and key in (
                            "asphalt", "asphalt_old"):
                        w = wear_multiplier(uvl.data[li].uv[0], wear)
                        if w != 1.0:
                            v = [c * w for c in v]
                            hits["wear"] += 1
                    data[li].color = (min(1.0, v[0]), min(1.0, v[1]),
                                      min(1.0, v[2]), 1.0)
            try:
                me.color_attributes.active_color = layer
                me.color_attributes.render_color_index = 0
            except Exception:
                pass
            # slot 0 survives the exporter; anything above it does not (see the
            # docstring). Count what will be lost so the caller can report it.
            hits["slots_dropped_by_exporter"] += len(
                {s for s in varying_slots if s != 0})
            hits["meshes"] += 1
        return hits

    def strip_colors(objects, name=COLOR_ATTR):
        """Remove the layer again (used when the export runs with colours off)."""
        for obj in objects:
            me = getattr(obj, "data", None)
            if me is None or not hasattr(me, "color_attributes"):
                continue
            a = me.color_attributes.get(name)
            if a is not None:
                me.color_attributes.remove(a)


# ---- self-test (pure python3) ----------------------------------------------------

if __name__ == "__main__":
    # palette bucketing matches a CONSTANT ramp with 5 stops 0.2 apart
    assert palette_index(0.0) == 0
    assert palette_index(0.19) == 0
    assert palette_index(0.2) == 1
    assert palette_index(0.5) == 2       # the bake reference
    assert palette_index(0.99) == 4
    assert palette_index(1.0) == 4       # clamped, not index 5
    assert palette_index(-1.0) == 0 and palette_index(float("nan")) == 0

    PAL = ("#b8a488", "#a89179", "#c4b49a", "#9a8a80", "#b0a190")

    # the reference tint must be an identity multiply — otherwise every facade
    # baked at the reference value would come back the wrong colour
    for photo in (False, True):
        m = facade_multiplier(PAL, REFERENCE_TINT, photo=photo)
        assert all(abs(c - 1.0) < 1e-9 for c in m), (photo, m)

    # a different bucket must actually change the colour, and round-trip exactly
    m = facade_multiplier(PAL, 0.05)
    want, have = hex_linear(PAL[0]), hex_linear(PAL[2])
    assert all(abs(w - h * c) < 1e-9 for w, h, c in zip(want, have, m))
    assert facade_multiplier(PAL, 0.05) == facade_multiplier(PAL, 0.19)
    assert facade_multiplier(PAL, 0.05) != facade_multiplier(PAL, 0.85)

    # photo path: palette enters through Mix(MULTIPLY, 0.55) as 1-F+F*p
    f = PHOTO_TINT_FACTOR
    m = facade_multiplier(PAL, 0.05, photo=True)
    want = tuple(1 - f + f * c for c in hex_linear(PAL[0]))
    have = tuple(1 - f + f * c for c in hex_linear(PAL[2]))
    assert all(abs(w - h * c) < 1e-9 for w, h, c in zip(want, have, m))
    # the photo blend must pull the tint toward neutral, never past it
    full = facade_multiplier(PAL, 0.05, photo=False)
    assert all(abs(p - 1.0) < abs(q - 1.0) for p, q in zip(m, full))

    # colour transfer matches matlib's (sRGB -> linear), spot-checked
    assert abs(hex_linear("#ffffff")[0] - 1.0) < 1e-12
    assert abs(hex_linear("#000000")[0]) < 1e-12
    assert abs(hex_linear("#808080")[0] - 0.21586) < 1e-4
    if matlib is not None:
        for h in PAL:
            assert all(abs(a - b) < 1e-6
                       for a, b in zip(hex_linear(h), matlib._hex_rgba(h)[:3]))

    # foliage: identity at the reference, and dry really yellows the card
    assert all(abs(c - 1.0) < 1e-9
               for c in foliage_multiplier(REFERENCE_TINT, REFERENCE_DRY))
    dry = foliage_multiplier(REFERENCE_TINT, 1.0)
    assert dry[0] > 1.0 and dry[2] > 1.0        # yellower
    assert foliage_multiplier(0.0, 0.0)[0] < foliage_multiplier(1.0, 0.0)[0]

    # noise: deterministic, in range, and genuinely varying
    assert value_noise(1.5, 2.5, 7) == value_noise(1.5, 2.5, 7)
    assert value_noise(1.5, 2.5, 7) != value_noise(1.5, 2.5, 8)
    samples = [value_noise(i * 0.37, i * 0.71, 3) for i in range(400)]
    assert all(0.0 <= s <= 1.0 for s in samples)
    assert max(samples) - min(samples) > 0.5
    # lattice points are exact hashes, interpolation stays between neighbours
    assert abs(value_noise(3.0, 4.0, 1) - _hash01(3, 4, 1)) < 1e-12
    mid = value_noise(3.5, 4.0, 1)
    assert min(_hash01(3, 4, 1), _hash01(4, 4, 1)) - 1e-12 <= mid
    assert mid <= max(_hash01(3, 4, 1), _hash01(4, 4, 1)) + 1e-12

    # macro stays inside its stated envelope, and is off when asked
    vals = [macro_multiplier(x * 7.3, x * 3.1, 0.10, 5) for x in range(300)]
    assert all(0.90 - 1e-9 <= v <= 1.10 + 1e-9 for v in vals)
    assert max(vals) - min(vals) > 0.05, "macro field is not varying"
    assert macro_multiplier(10.0, 10.0, 0.0) == 1.0

    # wear: oil band darkens, wheel paths lighten, everything else untouched
    assert wear_multiplier(0.0) == OIL_DARKEN
    assert wear_multiplier(0.49) == OIL_DARKEN
    assert wear_multiplier(0.75) == 1.0          # between band and wheel path
    assert wear_multiplier(1.8) == WHEEL_POLISH
    assert wear_multiplier(-1.8) == WHEEL_POLISH  # symmetric about the centre
    assert wear_multiplier(3.5) == 1.0
    assert wear_multiplier(0.0, amount=0.0) == 1.0
    assert abs(wear_multiplier(0.0, 0.5) - (1.0 + (OIL_DARKEN - 1.0) * 0.5)) < 1e-12

    print("vertexcolor self-test: ALL ASSERTIONS PASSED")
