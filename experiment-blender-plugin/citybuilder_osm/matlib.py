"""Procedural material library (bpy) — SPEC.md §matlib.

MATERIALS maps every key of SPEC.md's fixed material vocabulary (plus
lamp_head, sign_red, sign_white, landmark_steel) to (display_name, builder).
get(key) returns a cached bpy material named "CB <key>", rebuilding the node
graph if the cached datablock lost it. get(key, color="#rrggbb") returns a
tinted variant cached as "CB <key> <hex>" (landmarks: painted steel).

All looks are procedural Principled-BSDF node graphs (no image textures) so
generated .blends stay self-contained. The facade window grid and lit-window
emission are driven by UV-in-metres (u = metres along wall, v = metres up)
plus the per-face float attribute "tint" — roofs.py guarantees both. Every
material also sets mat.diffuse_color (and viewport roughness/metallic) so
Solid/Workbench shading reads sensibly.

Self-test (needs Blender's bpy):
    blender --background --factory-startup --python citybuilder_osm/matlib.py
"""
import math
import os

import bpy


# ---- colour helpers -----------------------------------------------------------

def _hex_rgba(h, mul=1.0):
    """'#rrggbb' → linear-space RGBA tuple; mul scales lightness (for ±variation)."""
    h = h.lstrip("#")
    def lin(u):
        return u / 12.92 if u <= 0.04045 else ((u + 0.055) / 1.055) ** 2.4
    r, g, b = (int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    return (min(1.0, lin(r) * mul), min(1.0, lin(g) * mul), min(1.0, lin(b) * mul), 1.0)


def _norm_hex(color):
    """Normalise '#C03', 'c0362c', '#C0362C' → '#c0362c' (cache-name stable)."""
    c = str(color).lstrip("#").lower()
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    return "#" + c


# ---- node helpers -------------------------------------------------------------

def _set(node, names, value):
    """Set the first existing input socket among candidate names (API drift-proof)."""
    if isinstance(names, str):
        names = (names,)
    for n in names:
        s = node.inputs.get(n)
        if s is not None:
            s.default_value = value
            return s
    return None


def _in(node, ident):
    """Input socket by identifier (ShaderNodeMix has same-named sockets per type)."""
    for s in node.inputs:
        if s.identifier == ident:
            return s
    return node.inputs[ident]


def _outp(node, ident):
    for s in node.outputs:
        if s.identifier == ident:
            return s
    return node.outputs[ident]


def _reset(mat, view_hex, rough=0.8, metal=0.0):
    """Wipe node tree → Output + Principled; set viewport display. Returns (nt, bsdf)."""
    if mat.node_tree is None:   # Blender 5.x makes trees by default; legacy datablocks may not
        mat.use_nodes = True    # (deprecated but the only enabler for such blocks)
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (380, 0)
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (60, 0)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    col = _hex_rgba(view_hex)
    _set(bsdf, "Base Color", col)
    _set(bsdf, "Roughness", rough)
    _set(bsdf, "Metallic", metal)
    mat.diffuse_color = col          # Solid-mode viewport colour (contract)
    mat.roughness = rough
    mat.metallic = metal
    return nt, bsdf


def _math(nt, op, a=None, b=None, loc=(0, 0), clamp=False):
    """Math node; a/b may be constants or output sockets to link."""
    n = nt.nodes.new("ShaderNodeMath")
    n.operation = op
    n.location = loc
    n.use_clamp = clamp
    for i, v in enumerate((a, b)):
        if isinstance(v, (int, float)):
            n.inputs[i].default_value = float(v)
        elif v is not None:
            nt.links.new(v, n.inputs[i])
    return n


def _ramp(nt, stops, loc=(0, 0), interp="LINEAR"):
    """ColorRamp with exactly `stops` = [(pos, rgba), ...]."""
    n = nt.nodes.new("ShaderNodeValToRGB")
    n.location = loc
    cr = n.color_ramp
    cr.interpolation = interp
    while len(cr.elements) > 1:
        cr.elements.remove(cr.elements[-1])
    cr.elements[0].position, cr.elements[0].color = stops[0]
    for pos, col in stops[1:]:
        e = cr.elements.new(pos)
        e.color = col
    return n


def _noise(nt, coords, scale, detail=2.0, loc=(0, 0)):
    n = nt.nodes.new("ShaderNodeTexNoise")
    n.location = loc
    _set(n, "Scale", scale)
    _set(n, "Detail", detail)
    if coords is not None:
        nt.links.new(coords, n.inputs["Vector"])
    return n


def _mix(nt, data_type="RGBA", blend="MIX", loc=(0, 0)):
    n = nt.nodes.new("ShaderNodeMix")
    n.data_type = data_type
    if data_type == "RGBA":
        n.blend_type = blend
    n.location = loc
    return n


def _frame(nt, label, *nodes):
    f = nt.nodes.new("NodeFrame")
    f.label = label
    for n in nodes:
        n.parent = f
    return f


# ---- global look knobs (v0.9 photoreal pass) ----------------------------------
# build.py calls set_look() before any material is built. These are the dials
# that separate "correct geometry with a texture on it" from a game surface.
_LOOK = {
    "wetness": 0.0,     # 0 dry .. 1 soaked; roughness down, albedo down, puddles
    "macro": 1.0,       # 0..1 amount of large-scale albedo/roughness variation
    "wear": 1.0,        # 0..1 scales paint erosion and asphalt patchiness
}
_WEAR = {"paint": 0.45}   # max fraction of paint eroded at wear = 1


def set_look(**kw):
    """Set the global surface look (wetness / macro / wear), clamped to 0..1."""
    for k, v in kw.items():
        if k in _LOOK and v is not None:
            _LOOK[k] = max(0.0, min(1.0, float(v)))
    _WEAR["paint"] = 0.45 * _LOOK["wear"]
    return dict(_LOOK)


def look_key():
    """Stamp identifying the look a material was built with.

    These dials change the NODE GRAPH, not just a value, so a cached material
    built under the old look is wrong rather than merely stale — dragging the
    wetness slider and rebuilding would otherwise render a dry city.
    """
    return "|".join(f"{k}{_LOOK[k]:.3f}" for k in sorted(_LOOK))


def _macro_variation(nt, color_socket, tc, amount=0.18, scale=0.012,
                     loc=(-320, 300)):
    """Multiply a very-low-frequency (≈80 m) brightness field onto a colour.

    One 2 K tile repeated across a whole city is the loudest "this is CG" tell
    at the grazing angles a driver camera actually uses. This breaks the repeat
    at a scale no texture contains, so it reads as weathering rather than
    tiling. Returns the varied colour socket (or the input when disabled).
    """
    amt = amount * _LOOK["macro"]
    if amt <= 1e-4:
        return color_socket
    x, y = loc
    n = _noise(nt, tc.outputs["Object"], scale, 3.0, (x - 460, y))
    mr = nt.nodes.new("ShaderNodeMapRange")
    mr.location = (x - 240, y)
    mr.label = "macro variation"
    _set(mr, "From Min", 0.0)
    _set(mr, "From Max", 1.0)
    _set(mr, "To Min", 1.0 - amt)
    _set(mr, "To Max", 1.0 + amt)
    nt.links.new(n.outputs["Fac"], _in(mr, "Value"))
    gray = nt.nodes.new("ShaderNodeCombineColor")
    gray.location = (x - 60, y - 120)
    for ch in ("Red", "Green", "Blue"):
        nt.links.new(_outp(mr, "Result"), gray.inputs[ch])
    m = _mix(nt, "RGBA", "MULTIPLY", (x + 140, y))
    m.label = "x macro"
    _in(m, "Factor_Float").default_value = 1.0
    nt.links.new(color_socket, _in(m, "A_Color"))
    nt.links.new(gray.outputs["Color"], _in(m, "B_Color"))
    return _outp(m, "Result_Color")


def _wetness(nt, bsdf, tc, color_socket=None, loc=(-320, -560)):
    """Wet-road layer: puddles in a low-frequency mask, damp sheen everywhere.

    A dry road is uniformly rough and reads matte and dead. Even slight wetness
    gives specular breakup and reflections, which is most of why film-plate and
    game roads look like roads. Overrides Roughness (and darkens Base Color)
    only when the wetness dial is up, so dry builds are untouched.
    """
    w = _LOOK["wetness"]
    if w <= 1e-4:
        return color_socket
    x, y = loc
    n = _noise(nt, tc.outputs["Object"], 0.035, 4.0, (x - 460, y))
    pud = nt.nodes.new("ShaderNodeMapRange")
    pud.location = (x - 240, y)
    pud.label = "puddle mask"
    # higher wetness => the mask floods a larger share of the surface
    _set(pud, "From Min", 0.72 - 0.45 * w)
    _set(pud, "From Max", 0.86 - 0.30 * w)
    _set(pud, "To Min", 0.25 * w)   # damp sheen even outside the puddles
    _set(pud, "To Max", 1.0)
    pud.clamp = True
    nt.links.new(n.outputs["Fac"], _in(pud, "Value"))

    rough = _mix(nt, "FLOAT", loc=(x, y))
    rough.label = "rough: dry / wet"
    nt.links.new(_outp(pud, "Result"), _in(rough, "Factor_Float"))
    if bsdf.inputs["Roughness"].is_linked:
        nt.links.new(bsdf.inputs["Roughness"].links[0].from_socket,
                     _in(rough, "A_Float"))
    else:
        _in(rough, "A_Float").default_value = bsdf.inputs["Roughness"].default_value
    _in(rough, "B_Float").default_value = 0.055
    nt.links.new(_outp(rough, "Result_Float"), bsdf.inputs["Roughness"])
    _set(bsdf, "IOR", 1.42)

    if color_socket is not None:
        dark = _mix(nt, "RGBA", "MULTIPLY", (x, y + 220))
        dark.label = "wet darkening"
        nt.links.new(_outp(pud, "Result"), _in(dark, "Factor_Float"))
        nt.links.new(color_socket, _in(dark, "A_Color"))
        _in(dark, "B_Color").default_value = (0.55, 0.55, 0.58, 1.0)
        color_socket = _outp(dark, "Result_Color")
        nt.links.new(color_socket, bsdf.inputs["Base Color"])
    return color_socket


def _rough_noise(nt, bsdf, coords, rough, amp, scale, loc=(-700, -260)):
    """Noise → Map Range → Roughness = rough ± amp (worn-surface breakup)."""
    n = _noise(nt, coords, scale, 2.0, loc)
    mr = nt.nodes.new("ShaderNodeMapRange")
    mr.location = (loc[0] + 240, loc[1])
    _set(mr, "From Min", 0.0)
    _set(mr, "From Max", 1.0)
    _set(mr, "To Min", rough - amp)
    _set(mr, "To Max", rough + amp)
    nt.links.new(n.outputs["Fac"], _in(mr, "Value"))
    nt.links.new(_outp(mr, "Result"), bsdf.inputs["Roughness"])


# ---- builder factories --------------------------------------------------------

def _plain(hexcol, rough=0.8, metal=0.0):
    """Uniform Principled material."""
    def build(mat):
        _reset(mat, hexcol, rough, metal)
    return build


def _mottled(hexcol, rough, var=0.06, scale=0.08, detail=6.0, rough_var=0.0,
             lo=None, hi=None, macro=0.0, wet=False):
    """Object-space noise → ColorRamp lightness (or lo→hi hue) variation.

    Object coords are metres for the merged city objects (origin, scale 1), so
    `scale` reads as cycles/metre — asphalt's 0.08 ≈ 12 m wear patches.
    macro/wet add the v0.9 look layers to the procedural (offline) path so a
    no-network build gets the same treatment as the photo one.
    """
    def build(mat):
        nt, bsdf = _reset(mat, hexcol, rough)
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.location = (-980, -40)
        n = _noise(nt, tc.outputs["Object"], scale, detail, (-720, 40))
        stops = [(0.0, _hex_rgba(lo) if lo else _hex_rgba(hexcol, 1.0 - var)),
                 (1.0, _hex_rgba(hi) if hi else _hex_rgba(hexcol, 1.0 + var))]
        ramp = _ramp(nt, stops, (-480, 40))
        nt.links.new(n.outputs["Fac"], ramp.inputs["Fac"])
        col = _macro_variation(nt, ramp.outputs["Color"], tc, amount=macro)
        nt.links.new(col, bsdf.inputs["Base Color"])
        if rough_var:
            _rough_noise(nt, bsdf, tc.outputs["Object"], rough, rough_var, scale * 6.0)
        if wet:
            _wetness(nt, bsdf, tc, col)
    return build


def _marking(hexcol, rough=0.75):
    """Road paint (EN-1436 worn, never pure white).

    Two things sell painted lines: they are dirty grey-white, not #fff, and
    they are eaten away where tyres run. A high-frequency noise mask blends the
    paint back toward the asphalt underneath it, so lines look scrubbed rather
    than freshly stencilled. `wear` is the global road-wear amount.
    """
    def build(mat):
        nt, bsdf = _reset(mat, hexcol, rough)
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.location = (-1240, 0)
        # erosion mask: fine noise, thresholded soft — patchy, not speckled
        n = _noise(nt, tc.outputs["Object"], 2.2, 5.0, (-1020, 120))
        mr = nt.nodes.new("ShaderNodeMapRange")
        mr.location = (-820, 120)
        mr.label = "paint erosion"
        _set(mr, "From Min", 0.38)
        _set(mr, "From Max", 0.72)
        _set(mr, "To Min", 0.0)
        _set(mr, "To Max", _WEAR["paint"])
        mr.clamp = True
        nt.links.new(n.outputs["Fac"], _in(mr, "Value"))
        worn = _mix(nt, "RGBA", "MIX", (-560, 60))
        worn.label = "paint / asphalt showing through"
        nt.links.new(_outp(mr, "Result"), _in(worn, "Factor_Float"))
        _in(worn, "A_Color").default_value = _hex_rgba(hexcol)
        _in(worn, "B_Color").default_value = _hex_rgba("#4a4a48")
        col = _macro_variation(nt, _outp(worn, "Result_Color"), tc, amount=0.10,
                               loc=(-320, 60))
        nt.links.new(col, bsdf.inputs["Base Color"])
        _rough_noise(nt, bsdf, tc.outputs["Object"], rough, 0.05, 0.6)
        _wetness(nt, bsdf, tc, col)
    return build


def _bricks(hexcol, mortar_hex, row, width, rough, offset=0.5, coords="UV",
            mortar_size=0.02):
    """Brick Texture in UV-metres (Mapping scale 1): row/width are metres.

    sidewalk: 1.2×1.2 aligned concrete slabs; paver: 0.45 rows running bond;
    roof_tile: 0.35 rows (Object coords — roof caps carry no UVs).
    """
    def build(mat):
        nt, bsdf = _reset(mat, hexcol, rough)
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.location = (-1180, 0)
        mp = nt.nodes.new("ShaderNodeMapping")
        mp.location = (-1000, 0)
        nt.links.new(tc.outputs[coords], mp.inputs["Vector"])
        br = nt.nodes.new("ShaderNodeTexBrick")
        br.location = (-760, 60)
        br.offset = offset            # 0 = aligned grid slabs, 0.5 = running bond
        br.offset_frequency = 2
        br.squash = 1.0
        nt.links.new(mp.outputs["Vector"], br.inputs["Vector"])
        _set(br, "Color1", _hex_rgba(hexcol))
        _set(br, "Color2", _hex_rgba(hexcol, 0.93))   # subtle per-brick variation
        _set(br, "Mortar", _hex_rgba(mortar_hex))
        _set(br, "Scale", 1.0)                         # keep UV metres 1:1
        _set(br, "Mortar Size", mortar_size)
        _set(br, "Mortar Smooth", 0.1)
        _set(br, "Brick Width", width)
        _set(br, "Row Height", row)
        nt.links.new(br.outputs["Color"], bsdf.inputs["Base Color"])
        # mortar recesses read rougher: rough + Fac(1 in mortar) * 0.06
        add = _math(nt, "ADD", rough, None, (-480, -160), clamp=True)
        sc = _math(nt, "MULTIPLY", br.outputs["Fac"], 0.06, (-620, -200))
        nt.links.new(sc.outputs[0], add.inputs[1])
        nt.links.new(add.outputs[0], bsdf.inputs["Roughness"])
    return build


# ---- photo-PBR layer (Phase 0) --------------------------------------------------
# build.py calls set_textures(texcache.ensure(...)) before materials are built;
# keys present in _TEXTURES get photographic builders (cached as "CB <key> T"),
# everything else keeps the procedural recipes below. Empty dict = fully offline.

_TEXTURES = {}


def set_textures(maps):
    """maps: {key: {"size_m", "color", "normal"?, "rough"?, "ao"?}} from texcache."""
    global _TEXTURES
    _TEXTURES = maps or {}


def _img_node(nt, path, srgb, loc):
    img = bpy.data.images.load(path, check_existing=True)
    img.colorspace_settings.name = "sRGB" if srgb else "Non-Color"
    n = nt.nodes.new("ShaderNodeTexImage")
    n.image = img
    n.extension = "REPEAT"
    n.location = loc
    return n


def _photo_chain(nt, maps, coords="UV", loc=(-1600, 0), value_mul=1.0,
                 tint_hex=None, ao_mix=0.75, normal_strength=1.0):
    """Image-PBR subgraph: returns {"color": socket, "rough": socket?, "normal": socket?}.

    Mapping scale = 1/size_m — UVs and Object coords are both metres, so one
    texture tile spans its real physical size.
    """
    x, y = loc
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (x, y)
    mp = nt.nodes.new("ShaderNodeMapping")
    mp.location = (x + 180, y)
    s = 1.0 / max(0.1, maps.get("size_m", 2.0))
    mp.inputs["Scale"].default_value = (s, s, s)
    nt.links.new(tc.outputs[coords], mp.inputs["Vector"])
    out = {}

    col = _img_node(nt, maps["color"], True, (x + 420, y + 160))
    nt.links.new(mp.outputs["Vector"], col.inputs["Vector"])
    col_socket = col.outputs["Color"]
    if maps.get("ao"):
        ao = _img_node(nt, maps["ao"], False, (x + 420, y + 460))
        nt.links.new(mp.outputs["Vector"], ao.inputs["Vector"])
        m = _mix(nt, "RGBA", "MULTIPLY", (x + 720, y + 260))
        m.label = "AO"
        _in(m, "Factor_Float").default_value = ao_mix
        nt.links.new(col_socket, _in(m, "A_Color"))
        nt.links.new(ao.outputs["Color"], _in(m, "B_Color"))
        col_socket = _outp(m, "Result_Color")
    if tint_hex or value_mul != 1.0:
        t = _mix(nt, "RGBA", "MULTIPLY", (x + 920, y + 160))
        t.label = "tint"
        _in(t, "Factor_Float").default_value = 1.0
        nt.links.new(col_socket, _in(t, "A_Color"))
        _in(t, "B_Color").default_value = _hex_rgba(tint_hex or "#ffffff", value_mul)
        col_socket = _outp(t, "Result_Color")
    out["color"] = col_socket

    if maps.get("rough"):
        rg = _img_node(nt, maps["rough"], False, (x + 420, y - 160))
        nt.links.new(mp.outputs["Vector"], rg.inputs["Vector"])
        out["rough"] = rg.outputs["Color"]
    if maps.get("normal"):
        nm = _img_node(nt, maps["normal"], False, (x + 420, y - 460))
        nt.links.new(mp.outputs["Vector"], nm.inputs["Vector"])
        nmap = nt.nodes.new("ShaderNodeNormalMap")
        nmap.location = (x + 720, y - 460)
        _set(nmap, "Strength", normal_strength)
        nt.links.new(nm.outputs["Color"], nmap.inputs["Color"])
        out["normal"] = nmap.outputs["Normal"]
    return out


def _asphalt_wear(nt, bsdf, color_socket, loc=(-700, 500)):
    """Wheel-path + oil-band wear multiplied onto the road surface.

    Road sweep UVs: u = lateral metres from the centerline, so |u| < 0.5 is the
    lane-centre oil band and 1.0–2.7 covers wheel paths of a 3.0–3.6 m lane.
    Noise-masked so it reads patchy, not painted. Returns the worn color socket.
    """
    x, y = loc
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (x - 500, y)
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    sep.location = (x - 320, y + 60)
    nt.links.new(tc.outputs["UV"], sep.inputs["Vector"])
    au = _math(nt, "ABSOLUTE", sep.outputs["X"], None, (x - 140, y + 60))
    au.label = "|lateral m|"
    patch = _noise(nt, tc.outputs["Object"], 0.05, 3.0, (x - 320, y - 220))
    pmask = _math(nt, "MULTIPLY", patch.outputs["Fac"], 0.9, (x - 140, y - 160))

    oil = _math(nt, "LESS_THAN", au.outputs[0], 0.5, (x + 40, y + 120))
    oil.label = "oil band"
    ofac = _math(nt, "MULTIPLY", oil.outputs[0], pmask.outputs[0], (x + 220, y + 100))
    omix = _mix(nt, "RGBA", "MULTIPLY", (x + 420, y + 80))
    omix.label = "oil dark"
    nt.links.new(ofac.outputs[0], _in(omix, "Factor_Float"))
    nt.links.new(color_socket, _in(omix, "A_Color"))
    _in(omix, "B_Color").default_value = (0.80, 0.80, 0.82, 1.0)

    wlo = _math(nt, "GREATER_THAN", au.outputs[0], 1.0, (x + 40, y - 60))
    whi = _math(nt, "LESS_THAN", au.outputs[0], 2.7, (x + 40, y - 200))
    wband = _math(nt, "MULTIPLY", wlo.outputs[0], whi.outputs[0], (x + 220, y - 120))
    wband.label = "wheel paths"
    wfac = _math(nt, "MULTIPLY", wband.outputs[0], pmask.outputs[0], (x + 400, y - 160))
    wmix = _mix(nt, "RGBA", "MULTIPLY", (x + 620, y - 40))
    wmix.label = "wheel polish (lighter)"
    nt.links.new(wfac.outputs[0], _in(wmix, "Factor_Float"))
    nt.links.new(_outp(omix, "Result_Color"), _in(wmix, "A_Color"))
    _in(wmix, "B_Color").default_value = (1.10, 1.10, 1.09, 1.0)
    return _outp(wmix, "Result_Color")


# per-key photo recipe: viewport hex + options for _photo_chain / wear
# `wet` marks the surfaces rain actually pools on (carriageway, footway, plaza);
# `macro` is the large-scale variation amount that hides the texture repeat.
_PHOTO_SPECS = {
    "asphalt":       dict(hex="#2a2b2e", coords="UV", wear=True, value_mul=0.7,
                          rough_min=0.8, normal_strength=0.5, wet=True,
                          macro=0.22),
    "asphalt_old":   dict(hex="#242527", coords="UV", value_mul=0.75,
                          rough_min=0.82, normal_strength=0.5, wet=True,
                          macro=0.24),
    "sidewalk":      dict(hex="#9b968c", coords="UV", wet=True, macro=0.16,
                          rough_min=0.72),
    "paver":         dict(hex="#8a857c", coords="UV", wet=True, macro=0.18,
                          rough_min=0.72),
    "curb":          dict(hex="#a8a49c", coords="UV", value_mul=0.85, wet=True,
                          macro=0.14, rough_min=0.75),
    "concrete":      dict(hex="#8f8d88", coords="UV", value_mul=0.85, macro=0.14,
                          rough_min=0.80),
    "stone":         dict(hex="#b8a883", coords="UV", tint="#c8b795", macro=0.14,
                          rough_min=0.80),
    "roof_tile":     dict(hex="#9a5843", coords="Object", tint="#c07a58",
                          macro=0.16, rough_min=0.65),
    # A grass ROUGHNESS map dips well below 0.5 in places, and a near-horizontal
    # band viewed from 1.6 m is all grazing angle: the tree-lawn Fresnel-
    # mirrored the sky and rendered as a white stripe down every street. Same
    # class of bug as the flat-crown "navy stripes" already banked in PLAN §4.
    "grass":         dict(hex="#46602c", coords="Object", macro=0.22,
                          rough_min=0.88),
    "forest_floor":  dict(hex="#35471f", coords="Object", value_mul=0.75,
                          macro=0.22, rough_min=0.90),
    "gravel":        dict(hex="#8a8478", coords="Object", macro=0.18,
                          rough_min=0.88),
}


def _photo_builder(key, spec):
    """Generic photographic Principled builder for one vocabulary key."""
    def build(mat):
        maps = _TEXTURES[key]
        nt, bsdf = _reset(mat, spec["hex"], 0.9)
        ch = _photo_chain(nt, maps, coords=spec.get("coords", "UV"),
                          loc=(-1600, 0), value_mul=spec.get("value_mul", 1.0),
                          tint_hex=spec.get("tint"),
                          normal_strength=spec.get("normal_strength", 1.0))
        col = ch["color"]
        if spec.get("wear"):
            col = _asphalt_wear(nt, bsdf, col)
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.location = (-1900, -900)
        col = _macro_variation(nt, col, tc, amount=spec.get("macro", 0.18))
        nt.links.new(col, bsdf.inputs["Base Color"])
        if ch.get("rough"):
            rsock = ch["rough"]
            if spec.get("rough_min"):
                clamp = _math(nt, "MAXIMUM", rsock, spec["rough_min"], (-260, -220))
                clamp.label = "roughness floor (no sky mirror)"
                rsock = clamp.outputs[0]
            nt.links.new(rsock, bsdf.inputs["Roughness"])
        if ch.get("normal"):
            nt.links.new(ch["normal"], bsdf.inputs["Normal"])
        if spec.get("wet"):
            _wetness(nt, bsdf, tc, col)
    return build


# Facade palettes: 5 plausible wall colours chosen by the per-face "tint" attr,
# one palette per facade family (recognizer: plaster | brick | panel).
_WALL_PALETTE = ("#b8a488", "#a89179", "#c4b49a", "#9a8a80", "#b0a190")
_BRICK_PALETTE = ("#9a5040", "#8a4a3a", "#a25b46", "#7e4534", "#96544a")
_PANEL_PALETTE = ("#b5b3ae", "#a09e98", "#c2c0ba", "#8f8d86", "#adaca6")
_PALETTES = {"plaster": _WALL_PALETTE, "brick": _BRICK_PALETTE,
             "panel": _PANEL_PALETTE}
_GLASS_HEX = "#1c2226"
_GLOW_HEX = "#ffd9a0"

# Window band geometry (UV metres): floors every 3.2 m, window 1.0–2.2 m up
# (frac(v/3.2) in 0.31..0.69); columns every 2.6 m, band frac(u/2.6) 0.27..0.73.
_FLOOR_H, _WIN_V0, _WIN_V1 = 3.2, 0.31, 0.69
_COL_W, _WIN_U0, _WIN_U1 = 2.6, 0.27, 0.73

# Which window cells are lit at night: ONE per 2 x 2 block, i.e. 25%.
#
# This used to be a white-noise hash per cell thresholded at 0.82 ("~18% lit"),
# which is the right idea for a Cycles render and impossible for the game
# export. bakelib bakes this material to a tile of 2 columns x 2 floors
# (bakelib._FACADE_TILE), so the exported city only ever sees FOUR hash samples
# — WN(0,0), WN(1,0), WN(0,1), WN(1,1) — and they are the same four constants
# for every facade material in every city. Measured after the emissive bake was
# fixed to carry the mask: none of the four clears 0.82, so the whole city
# exported with ZERO lit windows. (The bug that hid this was the bake reading
# Emission COLOR only and throwing the mask away, which lit every texel — the
# whole-building night glow.)
#
# A fixed cell per block is deterministic, cannot roll snake-eyes, and repeats
# on exactly the period the baked base colour already repeats on, so the lit
# windows are no more regular than the window grid they sit in. Cycles renders
# lose the hash scatter; that is the price of one tile per material.
_LIT_CELL_U, _LIT_CELL_V = 1, 0    # lit column/floor parity within each block


def _lit_cell(nt, col_index, floor_index, loc=(0, 0)):
    """1.0 on the lit window cell of each 2 x 2 block, else 0.0.

    Parity via FRACT(i/2) rather than MODULO: FRACT is a - floor(a), so it
    stays in [0,1) for negative indices too, and a wall whose UV origin sits
    below grade must not emit a negative strength.
    """
    x, y = loc
    outs = []
    for i, (index, want) in enumerate(((col_index, _LIT_CELL_U),
                                       (floor_index, _LIT_CELL_V))):
        half = _math(nt, "MULTIPLY", index, 0.5, (x, y - i * 140))
        par = _math(nt, "FRACT", half.outputs[0], None, (x + 180, y - i * 140))
        odd = _math(nt, "MULTIPLY", par.outputs[0], 2.0, (x + 360, y - i * 140))
        odd.label = "odd cell" if want else "even cell"
        if want:
            outs.append(odd.outputs[0])
        else:
            inv = _math(nt, "SUBTRACT", 1.0, odd.outputs[0], (x + 540, y - i * 140))
            outs.append(inv.outputs[0])
    lit = _math(nt, "MULTIPLY", outs[0], outs[1], (x + 720, y - 70))
    lit.label = "25% of cells lit"
    return lit


def _build_wall(mat, photo=None, base="plaster"):
    """THE facade: window grid from UV metres + tint palette + lit windows.

    base = "plaster" | "brick" | "panel" picks the palette and the procedural
    wall pattern (brick = UV-metre TexBrick rows, panel = joint-line grid).
    photo = one texcache maps dict for the base texture (palette survives as a
    multiply tint). v0.7: the recognizer assigns brick/panel per building via
    dedicated material keys — the old in-shader tint>0.65 brick pick is gone."""
    palette = _PALETTES.get(base, _WALL_PALETTE)
    nt, bsdf = _reset(mat, palette[0], 0.8)
    ln = nt.links.new
    bsdf.location = (240, 0)
    for n in nt.nodes:
        if n.type == "OUTPUT_MATERIAL":
            n.location = (560, 0)

    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1960, 40)
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    sep.location = (-1780, 40)
    ln(tc.outputs["UV"], sep.inputs["Vector"])
    u, v = sep.outputs["X"], sep.outputs["Y"]

    # -- window grid ------------------------------------------------------------
    du = _math(nt, "DIVIDE", u, _COL_W, (-1560, 160))
    du.label = "u / column 2.6m"
    dv = _math(nt, "DIVIDE", v, _FLOOR_H, (-1560, -60))
    dv.label = "v / floor 3.2m"
    fu = _math(nt, "FRACT", du.outputs[0], None, (-1380, 220))
    fv = _math(nt, "FRACT", dv.outputs[0], None, (-1380, -120))
    gu = _math(nt, "GREATER_THAN", fu.outputs[0], _WIN_U0, (-1200, 280))
    lu = _math(nt, "LESS_THAN", fu.outputs[0], _WIN_U1, (-1200, 140))
    bu = _math(nt, "MULTIPLY", gu.outputs[0], lu.outputs[0], (-1020, 220))
    bu.label = "column band"
    gv = _math(nt, "GREATER_THAN", fv.outputs[0], _WIN_V0, (-1200, -60))
    lv = _math(nt, "LESS_THAN", fv.outputs[0], _WIN_V1, (-1200, -200))
    bv = _math(nt, "MULTIPLY", gv.outputs[0], lv.outputs[0], (-1020, -120))
    bv.label = "floor band"
    win = _math(nt, "MULTIPLY", bu.outputs[0], bv.outputs[0], (-840, 60))
    win.label = "window mask"
    _frame(nt, "Window grid (UV metres)", du, dv, fu, fv, gu, lu, bu, gv, lv, bv, win)

    # -- facade palette by tint attribute ----------------------------------------
    at = nt.nodes.new("ShaderNodeAttribute")
    at.attribute_name = "tint"
    at.attribute_type = "GEOMETRY"
    at.location = (-1560, -420)
    pal = _ramp(nt, [(i * 0.2, _hex_rgba(h)) for i, h in enumerate(palette)],
                (-1300, -420), interp="CONSTANT")
    pal.label = "facade palette"
    ln(at.outputs["Fac"], pal.inputs["Fac"])
    _frame(nt, "Facade colour (tint attr)", pal)

    # wall colour source: photo × palette tint, or procedural pattern per base
    wall_col = pal.outputs["Color"]
    if photo:
        pl = _photo_chain(nt, photo, coords="UV", loc=(-2400, 700))
        tintmix = _mix(nt, "RGBA", "MULTIPLY", (-960, 700))
        tintmix.label = "photo × palette (55%)"
        _in(tintmix, "Factor_Float").default_value = 0.55
        ln(pl["color"], _in(tintmix, "A_Color"))
        ln(pal.outputs["Color"], _in(tintmix, "B_Color"))
        wall_col = _outp(tintmix, "Result_Color")
        if pl.get("normal"):
            ln(pl["normal"], bsdf.inputs["Normal"])
        _frame(nt, "Photo wall (ambientCG)", tintmix)
    elif base == "brick":
        # UV-metre brick rows (0.083 m courses) multiplied by the tint palette
        mp = nt.nodes.new("ShaderNodeMapping")
        mp.location = (-1560, 700)
        ln(tc.outputs["UV"], mp.inputs["Vector"])
        br = nt.nodes.new("ShaderNodeTexBrick")
        br.location = (-1320, 700)
        br.offset = 0.5
        br.offset_frequency = 2
        ln(mp.outputs["Vector"], br.inputs["Vector"])
        _set(br, "Color1", _hex_rgba("#c9a598"))
        _set(br, "Color2", _hex_rgba("#b8907f"))
        _set(br, "Mortar", _hex_rgba("#cfc6b8"))
        _set(br, "Scale", 1.0)
        _set(br, "Mortar Size", 0.011)
        _set(br, "Mortar Smooth", 0.1)
        _set(br, "Brick Width", 0.21)
        _set(br, "Row Height", 0.083)
        bmix = _mix(nt, "RGBA", "MULTIPLY", (-1040, 700))
        bmix.label = "brick × palette"
        _in(bmix, "Factor_Float").default_value = 1.0
        ln(br.outputs["Color"], _in(bmix, "A_Color"))
        ln(pal.outputs["Color"], _in(bmix, "B_Color"))
        wall_col = _outp(bmix, "Result_Color")
        _frame(nt, "Brick courses (UV metres)", mp, br, bmix)
    elif base == "panel":
        # concrete panel joints: floor lines every 3.2 m, verticals every 6 m
        fv2 = _math(nt, "FRACT", dv.outputs[0], None, (-1560, 700))
        lh = _math(nt, "LESS_THAN", fv2.outputs[0], 0.035, (-1380, 700))
        du6 = _math(nt, "DIVIDE", u, 6.0, (-1560, 560))
        fu6 = _math(nt, "FRACT", du6.outputs[0], None, (-1380, 560))
        lv6 = _math(nt, "LESS_THAN", fu6.outputs[0], 0.014, (-1200, 560))
        joins = _math(nt, "MAXIMUM", lh.outputs[0], lv6.outputs[0], (-1200, 700))
        joins.label = "panel joints"
        dark = _mix(nt, "RGBA", "MULTIPLY", (-1020, 700))
        dark.label = "joint shadow"
        ln(joins.outputs[0], _in(dark, "Factor_Float"))
        ln(pal.outputs["Color"], _in(dark, "A_Color"))
        _in(dark, "B_Color").default_value = (0.72, 0.72, 0.72, 1.0)
        wall_col = _outp(dark, "Result_Color")
        _frame(nt, "Panel joints (UV metres)", fv2, lh, du6, fu6, lv6, joins, dark)

    # wall ↔ dark glass by window mask
    colmix = _mix(nt, "RGBA", "MIX", (-560, 40))
    colmix.label = "wall / glass"
    ln(win.outputs[0], _in(colmix, "Factor_Float"))
    ln(wall_col, _in(colmix, "A_Color"))
    _in(colmix, "B_Color").default_value = _hex_rgba(_GLASS_HEX)
    ln(_outp(colmix, "Result_Color"), bsdf.inputs["Base Color"])

    rmix = _mix(nt, "FLOAT", loc=(-560, -220))
    rmix.label = "rough: wall / glass"
    ln(win.outputs[0], _in(rmix, "Factor_Float"))
    _in(rmix, "A_Float").default_value = 0.8    # wall
    _in(rmix, "B_Float").default_value = 0.15   # glass
    ln(_outp(rmix, "Result_Float"), bsdf.inputs["Roughness"])

    # -- lit windows: one cell per 2 x 2 block ------------------------------------
    flu = _math(nt, "FLOOR", du.outputs[0], None, (-1380, -640))
    flu.label = "column index"
    flv = _math(nt, "FLOOR", dv.outputs[0], None, (-1380, -800))
    flv.label = "floor index"
    lit = _lit_cell(nt, flu.outputs[0], flv.outputs[0], (-1200, -700))
    # variety: dimmer for high-tint buildings — (1 − tint·0.5)
    th = _math(nt, "MULTIPLY", at.outputs["Fac"], 0.5, (-840, -880))
    variety = _math(nt, "SUBTRACT", 1.0, None, (-660, -880))
    ln(th.outputs[0], variety.inputs[1])
    gate = _math(nt, "MULTIPLY", win.outputs[0], lit.outputs[0], (-660, -700))
    gate2 = _math(nt, "MULTIPLY", gate.outputs[0], variety.outputs[0], (-480, -760))
    strength = _math(nt, "MULTIPLY", gate2.outputs[0], 2.0, (-300, -760))
    strength.label = "emission strength"
    _set(bsdf, ("Emission Color", "Emission"), _hex_rgba(_GLOW_HEX))
    ln(strength.outputs[0], bsdf.inputs["Emission Strength"])
    _frame(nt, "Lit windows (one cell per 2x2 block)",
           flu, flv, th, variety, gate, gate2, strength)


def _build_terrain(mat, photo=None):
    """Grass ↔ rock splat by per-face "rock" attribute + noise breakup.

    photo = {"grass": maps, "rock": maps|None} swaps the flat colours for
    photographic ground textures (Object coords — terrain UVs are metres/8)."""
    grass, rock = "#46602c", "#6f6a5f"
    nt, bsdf = _reset(mat, grass, 1.0)
    at = nt.nodes.new("ShaderNodeAttribute")
    at.attribute_name = "rock"
    at.attribute_type = "GEOMETRY"
    at.location = (-980, 60)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1220, -220)
    n = _noise(nt, tc.outputs["Object"], 0.05, 4.0, (-980, -220))
    # breakup: fac = clamp(rock + (noise − 0.5)·0.6) — softens the per-face steps
    off = _math(nt, "SUBTRACT", n.outputs["Fac"], 0.5, (-740, -220))
    amp = _math(nt, "MULTIPLY", off.outputs[0], 0.6, (-560, -220))
    fac = _math(nt, "ADD", at.outputs["Fac"], None, (-380, -60), clamp=True)
    nt.links.new(amp.outputs[0], fac.inputs[1])
    mx = _mix(nt, "RGBA", "MIX", (-180, 60))
    mx.label = "grass / rock"
    nt.links.new(fac.outputs[0], _in(mx, "Factor_Float"))
    if photo:
        g = _photo_chain(nt, photo["grass"], coords="Object", loc=(-2200, 400))
        nt.links.new(g["color"], _in(mx, "A_Color"))
        if g.get("normal"):
            nt.links.new(g["normal"], bsdf.inputs["Normal"])
        if photo.get("rock"):
            r = _photo_chain(nt, photo["rock"], coords="Object", loc=(-2200, 850))
            nt.links.new(r["color"], _in(mx, "B_Color"))
        else:
            _in(mx, "B_Color").default_value = _hex_rgba(rock)
    else:
        _in(mx, "A_Color").default_value = _hex_rgba(grass)
        _in(mx, "B_Color").default_value = _hex_rgba(rock)
    nt.links.new(_outp(mx, "Result_Color"), bsdf.inputs["Base Color"])


def _build_water(mat):
    """Dark gloss + noise-bump ripples; slight transmission when socket exists."""
    nt, bsdf = _reset(mat, "#12293c", 0.06)
    _set(bsdf, "IOR", 1.33)
    _set(bsdf, ("Transmission Weight", "Transmission"), 0.3)  # skipped if absent
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-940, -160)
    n = _noise(nt, tc.outputs["Object"], 0.5, 4.0, (-700, -160))
    bump = nt.nodes.new("ShaderNodeBump")
    bump.location = (-420, -160)
    _set(bump, "Strength", 0.15)
    nt.links.new(n.outputs["Fac"], bump.inputs["Height"])
    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])


def _build_manhole(mat):
    """Cast-iron cover: dark semi-metal with a concentric ring pattern.

    UVs are metres from the decal centre, so the rings are metre-true at any
    cover diameter. Rough enough not to mirror the sky, glossy enough to catch
    a highlight when the road is wet — which is exactly when you notice them.
    """
    nt, bsdf = _reset(mat, "#2e2f30", 0.55, metal=0.65)
    ln = nt.links.new
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1200, 0)
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    sep.location = (-1020, 0)
    ln(tc.outputs["UV"], sep.inputs["Vector"])
    # radius from the decal centre (UV is centred on the cover)
    sx = _math(nt, "MULTIPLY", sep.outputs["X"], sep.outputs["X"], (-840, 80))
    sy = _math(nt, "MULTIPLY", sep.outputs["Y"], sep.outputs["Y"], (-840, -60))
    ss = _math(nt, "ADD", sx.outputs[0], sy.outputs[0], (-660, 20))
    r = _math(nt, "SQRT", ss.outputs[0], None, (-500, 20))
    rings = _math(nt, "MULTIPLY", r.outputs[0], 26.0, (-340, 20))
    fr = _math(nt, "FRACT", rings.outputs[0], None, (-180, 20))
    band = _math(nt, "LESS_THAN", fr.outputs[0], 0.45, (-20, 20))
    band.label = "concentric ribs"
    colmix = _mix(nt, "RGBA", "MIX", (160, 60))
    ln(band.outputs[0], _in(colmix, "Factor_Float"))
    _in(colmix, "A_Color").default_value = _hex_rgba("#33342f")
    _in(colmix, "B_Color").default_value = _hex_rgba("#232421")
    col = _macro_variation(nt, _outp(colmix, "Result_Color"), tc, amount=0.10,
                           loc=(340, 300))
    ln(col, bsdf.inputs["Base Color"])
    rmix = _mix(nt, "FLOAT", loc=(160, -180))
    ln(band.outputs[0], _in(rmix, "Factor_Float"))
    _in(rmix, "A_Float").default_value = 0.62
    _in(rmix, "B_Float").default_value = 0.44
    ln(_outp(rmix, "Result_Float"), bsdf.inputs["Roughness"])
    _wetness(nt, bsdf, tc, col)


def _build_lamp_head(mat):
    """Warm emissive lamp lens."""
    nt, bsdf = _reset(mat, "#fff2d0", 0.4)
    _set(bsdf, ("Emission Color", "Emission"), _hex_rgba("#fff2d0"))
    _set(bsdf, "Emission Strength", 3.0)


_POSTER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "assets", "posters")


def _poster(filename):
    """Printed advertisement artwork shipped with the add-on.

    Real poster art beats a procedural rectangle here: an advert is legible
    graphic design, which noise cannot fake. Falls back to a plain panel if the
    file is missing so a trimmed install still builds.
    """
    def build(mat):
        path = os.path.join(_POSTER_DIR, filename)
        nt, bsdf = _reset(mat, "#8c8378", 0.80)
        if not os.path.exists(path):
            return
        img = bpy.data.images.get(filename)
        if img is None:
            try:
                img = bpy.data.images.load(path, check_existing=True)
            except Exception:
                return
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.image = img
        tex.location = (-520, 0)
        tex.extension = "EXTEND"
        nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
    return build


def _awning(hex_a, hex_b, stripe_m=0.28):
    """Striped awning canvas. Stripes come from UV metres, so they stay the same
    physical width whatever the shop's frontage is — a single flat colour made
    every canopy on a street look like the same canopy."""
    def build(mat):
        nt, bsdf = _reset(mat, hex_a, 0.88)
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.location = (-1100, 0)
        sep = nt.nodes.new("ShaderNodeSeparateXYZ")
        sep.location = (-920, 0)
        # Object coords are metres for the merged city objects, so stripe width
        # is physical and independent of the awning's size.
        nt.links.new(tc.outputs["Object"], sep.inputs["Vector"])
        div = _math(nt, "DIVIDE", sep.outputs["X"], stripe_m, (-740, 0))
        frac = _math(nt, "FRACT", div.outputs[0], None, (-580, 0))
        step = _math(nt, "GREATER_THAN", frac.outputs[0], 0.5, (-420, 0))
        mx = _mix(nt, "RGBA", "MIX", (-240, 0))
        mx.label = "awning stripes"
        nt.links.new(step.outputs[0], _in(mx, "Factor_Float"))
        _in(mx, "A_Color").default_value = _hex_rgba(hex_a)
        _in(mx, "B_Color").default_value = _hex_rgba(hex_b)
        nt.links.new(_outp(mx, "Result_Color"), bsdf.inputs["Base Color"])
    return build


def _tile_riser(hex_tile, hex_grout, tile_m=0.15):
    """Glazed tile stall riser: a grout grid in UV metres.

    Same trick as _awning — driving the grid from object metres keeps the tile a
    real 15 cm whatever the shop's frontage is. A butcher or a fishmonger tiles
    its riser so it can be hosed down, so the grid is a genuine trade signal
    rather than decoration.
    """
    def build(mat):
        nt, bsdf = _reset(mat, hex_tile, 0.22)
        tc = nt.nodes.new("ShaderNodeTexCoord")
        tc.location = (-1300, 0)
        sep = nt.nodes.new("ShaderNodeSeparateXYZ")
        sep.location = (-1120, 0)
        nt.links.new(tc.outputs["Object"], sep.inputs["Vector"])
        grout = None
        for i, axis in enumerate(("X", "Z")):
            div = _math(nt, "DIVIDE", sep.outputs[axis], tile_m, (-940, -i * 220))
            frac = _math(nt, "FRACT", div.outputs[0], None, (-780, -i * 220))
            # a thin band at each tile edge is the grout line
            line = _math(nt, "GREATER_THAN", frac.outputs[0], 0.90, (-620, -i * 220))
            grout = (line if grout is None else
                     _math(nt, "MAXIMUM", grout.outputs[0], line.outputs[0],
                           (-460, -110)))
        mx = _mix(nt, "RGBA", "MIX", (-260, 0))
        mx.label = "tile grout"
        nt.links.new(grout.outputs[0], _in(mx, "Factor_Float"))
        _in(mx, "A_Color").default_value = _hex_rgba(hex_tile)
        _in(mx, "B_Color").default_value = _hex_rgba(hex_grout)
        nt.links.new(_outp(mx, "Result_Color"), bsdf.inputs["Base Color"])
        # glazed tile is the glossiest thing on a shopfront
        _set(bsdf, "Roughness", 0.16)
    return build


def _build_pharma_cross(mat):
    """The green cross every European pharmacy hangs off its facade. Emissive,
    because it is a lit sign and reads at the end of a street when paint does
    not."""
    nt, bsdf = _reset(mat, "#1f8b46", 0.35)
    _set(bsdf, ("Emission Color", "Emission"), _hex_rgba("#3fd97a"))
    _set(bsdf, "Emission Strength", 6.0)


def _build_neon(mat):
    """Neon tube: strongly emissive so it reads as a light source, not paint."""
    nt, bsdf = _reset(mat, "#ff5bb0", 0.30)
    _set(bsdf, ("Emission Color", "Emission"), _hex_rgba("#ff77c0"))
    _set(bsdf, "Emission Strength", 12.0)


def _build_shop_light(mat):
    """Lit back wall of the shop cavity, seen THROUGH the glazing.

    Now that the cavity is a real box with a transparent pane at its mouth,
    this surface is visible, so the interior can glow from behind the glass
    instead of the pane having to fake it.
    """
    # Deliberately DIM and dark-warm. At 1.8-4.0 W over a near-white base the
    # interiors blew out to flat cream billboards and the cavity's depth, side
    # returns and shelves all disappeared — measured in the bench render. A shop
    # interior should be darker than the sunlit facade, with the glow reading as
    # light *inside* rather than a lightbox.
    nt, bsdf = _reset(mat, "#4a3620", 0.88)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-980, 0)
    n = _noise(nt, tc.outputs["Object"], 0.9, 3.0, (-780, 0))
    ramp = _ramp(nt, [(0.0, _hex_rgba("#33240f")), (1.0, _hex_rgba("#8a5f2c"))],
                 (-560, 0))
    nt.links.new(n.outputs["Fac"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])
    _set(bsdf, ("Emission Color", "Emission"), _hex_rgba("#ffcb8a"))
    span = _math(nt, "MULTIPLY", n.outputs["Fac"], 0.7, (-560, -220))
    strength = _math(nt, "ADD", span.outputs[0], 0.45, (-380, -220))
    strength.label = "interior glow 0.45..1.15"
    nt.links.new(strength.outputs[0], bsdf.inputs["Emission Strength"])


def _build_shop_glass(mat):
    """Shopfront glazing with the warm interior glowing through it.

    ONE opaque pane whose emission varies by noise — the same trick _build_wall
    uses for lit windows, and for the same reason. A transparent pane with a lit
    plane behind it relies on transmission/alpha behaving identically in EEVEE
    and Cycles, and an OPAQUE pane in front of a lit one just reads as a black
    hole (which is exactly what the first render showed). A lit shopfront is
    what makes a retail street look occupied rather than shuttered, so this
    needs to be robust, not clever.

    Shops are lit far more consistently than flats, so unlike the ~18 % window
    gate every pane glows here and only the STRENGTH varies — dim display to
    bright interior — which also stops a row of units reading as one flat wall
    of light.
    """
    # Base colour is a WARM mid-dark interior, not the near-black blue-grey a
    # real pane reflects: at 1-2 W emission a dark pane is simply washed out by
    # daylight and the street reads as shuttered (measured — the first two
    # renders both came back with black holes). Warm base + stronger emission
    # holds up under midday sun AND glows properly at golden hour/dusk.
    # Now that the cavity behind is a real lit volume, the pane's own glow is
    # only a FALLBACK for engines where alpha blending misbehaves — keep it low
    # or it adds to the interior and washes the whole shopfront out.
    nt, bsdf = _reset(mat, "#2b3138", 0.10, metal=0.0)
    _set(bsdf, ("Specular IOR Level", "Specular"), 0.55)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1000, -240)
    n = _noise(nt, tc.outputs["Object"], 0.22, 2.0, (-800, -240))
    span = _math(nt, "MULTIPLY", n.outputs["Fac"], 0.35, (-580, -240))
    strength = _math(nt, "ADD", span.outputs[0], 0.20, (-400, -240))
    strength.label = "glass fallback glow 0.20..0.55"
    _set(bsdf, ("Emission Color", "Emission"), _hex_rgba(_GLOW_HEX))
    nt.links.new(strength.outputs[0], bsdf.inputs["Emission Strength"])
    # Semi-transparent so the lit cavity behind actually shows through. The pane
    # KEEPS its own warm emission as a hedge: if alpha blending misbehaves in a
    # given engine/viewport the glass still reads warm rather than as a black
    # hole, which is the failure this whole feature already hit twice.
    _set(bsdf, "Alpha", 0.42)
    for attr, value in (("blend_method", "BLEND"),          # EEVEE Legacy
                        ("surface_render_method", "BLENDED"),  # EEVEE Next
                        ("shadow_method", "NONE")):
        try:
            setattr(mat, attr, value)
        except (AttributeError, TypeError):
            pass    # property absent on this Blender version — not fatal
    mat.use_backface_culling = False


def _build_curtain(mat):
    """Curtain-wall glass tower (Buildings v3): dark glass panes + mullion grid
    from UV metres (mullions every 1.5 m, floor lines every 3.2 m), tint-attr
    glass hue variation, ~14% of cells lit."""
    nt, bsdf = _reset(mat, "#1c2630", 0.15, metal=0.1)
    ln = nt.links.new
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1960, 40)
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    sep.location = (-1780, 40)
    ln(tc.outputs["UV"], sep.inputs["Vector"])
    u, v = sep.outputs["X"], sep.outputs["Y"]

    du = _math(nt, "DIVIDE", u, 1.5, (-1560, 160))
    du.label = "u / mullion 1.5m"
    dv = _math(nt, "DIVIDE", v, _FLOOR_H, (-1560, -60))
    fu = _math(nt, "FRACT", du.outputs[0], None, (-1380, 160))
    fv = _math(nt, "FRACT", dv.outputs[0], None, (-1380, -60))
    mu = _math(nt, "LESS_THAN", fu.outputs[0], 0.05, (-1200, 160))
    mv = _math(nt, "LESS_THAN", fv.outputs[0], 0.055, (-1200, -60))
    mull = _math(nt, "MAXIMUM", mu.outputs[0], mv.outputs[0], (-1020, 60))
    mull.label = "mullion mask"
    _frame(nt, "Mullion grid (UV metres)", du, dv, fu, fv, mu, mv, mull)

    at = nt.nodes.new("ShaderNodeAttribute")
    at.attribute_name = "tint"
    at.attribute_type = "GEOMETRY"
    at.location = (-1560, -420)
    glass = _ramp(nt, [(0.0, _hex_rgba("#16222c")), (0.5, _hex_rgba("#182a33")),
                       (1.0, _hex_rgba("#1d2b26"))], (-1300, -420))
    glass.label = "glass tints"
    ln(at.outputs["Fac"], glass.inputs["Fac"])

    colmix = _mix(nt, "RGBA", "MIX", (-560, 40))
    colmix.label = "glass / mullion"
    ln(mull.outputs[0], _in(colmix, "Factor_Float"))
    ln(glass.outputs["Color"], _in(colmix, "A_Color"))
    _in(colmix, "B_Color").default_value = _hex_rgba("#33383d")
    ln(_outp(colmix, "Result_Color"), bsdf.inputs["Base Color"])
    rmix = _mix(nt, "FLOAT", loc=(-560, -220))
    rmix.label = "rough: glass / mullion"
    ln(mull.outputs[0], _in(rmix, "Factor_Float"))
    _in(rmix, "A_Float").default_value = 0.12
    _in(rmix, "B_Float").default_value = 0.55
    ln(_outp(rmix, "Result_Float"), bsdf.inputs["Roughness"])
    mmix = _mix(nt, "FLOAT", loc=(-560, -380))
    mmix.label = "metal: glass / mullion"
    ln(mull.outputs[0], _in(mmix, "Factor_Float"))
    _in(mmix, "A_Float").default_value = 0.1
    _in(mmix, "B_Float").default_value = 0.8
    ln(_outp(mmix, "Result_Float"), bsdf.inputs["Metallic"])

    # lit cells (cooler office glow), suppressed on mullions. One cell per 2 x 2
    # block for the same reason the facade uses it — a white-noise gate does not
    # survive being baked to a 2-column x 2-floor tile (see _lit_cell).
    flu = _math(nt, "FLOOR", du.outputs[0], None, (-1380, -640))
    flv = _math(nt, "FLOOR", dv.outputs[0], None, (-1380, -800))
    lit = _lit_cell(nt, flu.outputs[0], flv.outputs[0], (-1200, -700))
    inv = _math(nt, "SUBTRACT", 1.0, None, (-840, -560))
    ln(mull.outputs[0], inv.inputs[1])
    gate = _math(nt, "MULTIPLY", lit.outputs[0], inv.outputs[0], (-400, -700))
    strength = _math(nt, "MULTIPLY", gate.outputs[0], 1.4, (-220, -700))
    strength.label = "emission strength"
    _set(bsdf, ("Emission Color", "Emission"), _hex_rgba("#dce8ff"))
    ln(strength.outputs[0], bsdf.inputs["Emission Strength"])
    _frame(nt, "Lit cells", flu, flv, inv, gate, strength)


def _build_storefront(mat):
    """Ground-floor storefront band: dark display glass with vertical frame
    mullions every 2.2 m (UV metres; the band is 4.2 m tall)."""
    nt, bsdf = _reset(mat, "#10161b", 0.15, metal=0.3)
    ln = nt.links.new
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1400, 0)
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    sep.location = (-1220, 0)
    ln(tc.outputs["UV"], sep.inputs["Vector"])
    du = _math(nt, "DIVIDE", sep.outputs["X"], 2.2, (-1040, 60))
    fu = _math(nt, "FRACT", du.outputs[0], None, (-860, 60))
    mull = _math(nt, "LESS_THAN", fu.outputs[0], 0.035, (-680, 60))
    mull.label = "frame mullions"
    colmix = _mix(nt, "RGBA", "MIX", (-480, 0))
    ln(mull.outputs[0], _in(colmix, "Factor_Float"))
    _in(colmix, "A_Color").default_value = _hex_rgba("#10161b")
    _in(colmix, "B_Color").default_value = _hex_rgba("#3a3f45")
    ln(_outp(colmix, "Result_Color"), bsdf.inputs["Base Color"])
    rmix = _mix(nt, "FLOAT", loc=(-480, -200))
    ln(mull.outputs[0], _in(rmix, "Factor_Float"))
    _in(rmix, "A_Float").default_value = 0.15
    _in(rmix, "B_Float").default_value = 0.5
    ln(_outp(rmix, "Result_Float"), bsdf.inputs["Roughness"])


# ---- grass card (Phase 2) -------------------------------------------------------
# The alpha blade-fan texture is generated in-process (no downloads): a
# deterministic LCG paints 15 tapered quadratic-Bézier blades into a 128²
# RGBA buffer — the port of the app's canvas grassBillboardTexture().

_GRASS_CARD_IMG = "CB grass_card"


def _grass_card_image(size=256):
    img = bpy.data.images.get(_GRASS_CARD_IMG)
    if img is not None and img.size[0] == size:
        return img
    S = size
    px = [0.0] * (S * S * 4)
    state = [987654321]

    def rnd():
        state[0] = (state[0] * 1664525 + 1013904223) & 0xFFFFFFFF
        return state[0] / 4294967296.0

    def paint(x, y, r, col):
        for iy in range(max(0, int(y - r)), min(S, int(y + r) + 2)):
            for ix in range(max(0, int(x - r)), min(S, int(x + r) + 2)):
                if (ix + 0.5 - x) ** 2 + (iy + 0.5 - y) ** 2 <= r * r:
                    o = (iy * S + ix) * 4
                    px[o], px[o + 1], px[o + 2], px[o + 3] = col[0], col[1], col[2], 1.0

    blades = 15
    for i in range(blades):
        root_x = S * (0.1 + 0.8 * i / (blades - 1) + (rnd() - 0.5) * 0.06)
        tip_x = root_x + (rnd() - 0.5) * S * 0.28
        tip_y = S * (0.08 + rnd() * 0.42)          # canvas-style: small = near top
        w = S * (0.035 + rnd() * 0.03)
        lo = 60 + int(rnd() * 24)
        c0 = ((lo - 14) / 255.0, (lo + 26) / 255.0, lo * 0.5 / 255.0)
        c1 = ((lo + 40) / 255.0, (lo + 78) / 255.0, lo * 0.6 / 255.0)
        mid_x = (root_x + tip_x) / 2.0 + (rnd() - 0.5) * S * 0.1
        steps = 56
        for k in range(steps + 1):
            t = k / steps
            cx = (1 - t) ** 2 * root_x + 2 * (1 - t) * t * mid_x + t * t * tip_x
            cy = (1 - t) ** 2 * S + 2 * (1 - t) * t * (S + tip_y) / 2.0 + t * t * tip_y
            col = tuple(c0[j] + (c1[j] - c0[j]) * t for j in range(3))
            paint(cx, S - 1 - cy, max(0.9, w * (1.0 - t) * 0.55), col)

    img = bpy.data.images.new(_GRASS_CARD_IMG, S, S, alpha=True)
    img.colorspace_settings.name = "sRGB"
    try:
        img.pixels.foreach_set(px)
    except AttributeError:
        img.pixels = px
    try:
        img.pack()
    except Exception:
        pass  # unpacked generated image still renders this session
    return img


_LEAF_CARD_IMG = "CB leaf_card"


def _leaf_card_image(size=256):
    """Alpha texture of a leaf CLUSTER — the canopy equivalent of the grass card.

    Tree crowns and verge shrubs were smooth ellipsoids of flat green, which is
    the single most obvious "procedural" tell in a street-level shot: real
    foliage has a ragged silhouette and light coming through it. A handful of
    these cards crossed on a jittered sphere reads as a canopy for a fraction
    of the polygons the blob cost.

    Deterministic LCG (no random, no time), generated in-process so offline
    builds are identical.
    """
    img = bpy.data.images.get(_LEAF_CARD_IMG)
    if img is not None and img.size[0] == size:
        return img
    S = size
    px = [0.0] * (S * S * 4)
    state = [20260727]

    def rnd():
        state[0] = (state[0] * 1664525 + 1013904223) & 0xFFFFFFFF
        return state[0] / 4294967296.0

    def leaf(cx, cy, a, b, ang, col):
        ca, sa = math.cos(ang), math.sin(ang)
        r = int(max(a, b)) + 2
        for iy in range(max(0, int(cy - r)), min(S, int(cy + r) + 1)):
            for ix in range(max(0, int(cx - r)), min(S, int(cx + r) + 1)):
                dx, dy = ix + 0.5 - cx, iy + 0.5 - cy
                u = (dx * ca + dy * sa) / a
                v = (-dx * sa + dy * ca) / b
                d = u * u + v * v
                if d <= 1.0:
                    o = (iy * S + ix) * 4
                    # darken toward the leaf edge so the cluster has depth
                    k = 0.72 + 0.28 * (1.0 - d)
                    px[o] = col[0] * k
                    px[o + 1] = col[1] * k
                    px[o + 2] = col[2] * k
                    px[o + 3] = 1.0

    for i in range(34):
        # cluster the leaves toward the centre; sqrt keeps the disc even
        rad = S * 0.40 * math.sqrt(rnd())
        th = rnd() * math.tau
        cx = S * 0.5 + rad * math.cos(th)
        cy = S * 0.5 + rad * math.sin(th)
        a = S * (0.055 + rnd() * 0.055)
        b = a * (0.42 + rnd() * 0.30)
        g = 92 + int(rnd() * 68)
        col = ((g - 46) / 255.0, (g + 18) / 255.0, (g * 0.42) / 255.0)
        leaf(cx, cy, a, b, rnd() * math.pi, col)

    img = bpy.data.images.new(_LEAF_CARD_IMG, S, S, alpha=True)
    img.colorspace_settings.name = "sRGB"
    try:
        img.pixels.foreach_set(px)
    except AttributeError:
        img.pixels = px
    try:
        img.pack()
    except Exception:
        pass
    return img


def _build_leaf_card(mat):
    """Alpha-clipped foliage card. Per-face attrs: tint (hue/value jitter),
    dry (0|1 → autumn). Double-sided, with a little subsurface so backlit
    leaves glow instead of going black."""
    nt, bsdf = _reset(mat, "#4d7a2e", 0.62)
    ln = nt.links.new
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = _leaf_card_image()
    tex.extension = "CLIP"
    tex.location = (-1200, 60)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1400, 60)
    ln(tc.outputs["UV"], tex.inputs["Vector"])

    at = nt.nodes.new("ShaderNodeAttribute")
    at.attribute_name = "tint"
    at.attribute_type = "GEOMETRY"
    at.location = (-1200, -280)
    ad = nt.nodes.new("ShaderNodeAttribute")
    ad.attribute_name = "dry"
    ad.attribute_type = "GEOMETRY"
    ad.location = (-1200, -470)
    season = _mix(nt, "RGBA", "MIX", (-940, -320))
    season.label = "summer / autumn"
    ln(ad.outputs["Fac"], _in(season, "Factor_Float"))
    _in(season, "A_Color").default_value = _hex_rgba("#8fbf63")
    _in(season, "B_Color").default_value = _hex_rgba("#c9a247")
    jit = nt.nodes.new("ShaderNodeMapRange")
    jit.location = (-940, -120)
    _set(jit, "From Min", 0.0)
    _set(jit, "From Max", 1.0)
    _set(jit, "To Min", 0.80)
    _set(jit, "To Max", 1.20)
    ln(at.outputs["Fac"], _in(jit, "Value"))
    gray = nt.nodes.new("ShaderNodeCombineColor")
    gray.location = (-820, -450)
    for ch in ("Red", "Green", "Blue"):
        ln(_outp(jit, "Result"), gray.inputs[ch])
    vmul = _mix(nt, "RGBA", "MULTIPLY", (-700, -240))
    vmul.label = "tint value jitter"
    _in(vmul, "Factor_Float").default_value = 1.0
    ln(_outp(season, "Result_Color"), _in(vmul, "A_Color"))
    ln(gray.outputs["Color"], _in(vmul, "B_Color"))
    tintmul = _mix(nt, "RGBA", "MULTIPLY", (-460, 40))
    tintmul.label = "card x instance colour"
    _in(tintmul, "Factor_Float").default_value = 1.0
    ln(tex.outputs["Color"], _in(tintmul, "A_Color"))
    ln(_outp(vmul, "Result_Color"), _in(tintmul, "B_Color"))
    ln(_outp(tintmul, "Result_Color"), bsdf.inputs["Base Color"])

    cut = _math(nt, "GREATER_THAN", tex.outputs["Alpha"], 0.5, (-460, -200))
    cut.label = "alpha clip 0.5"
    ln(cut.outputs[0], bsdf.inputs["Alpha"])
    # backlit foliage: a touch of subsurface stops shaded leaves reading black
    _set(bsdf, ("Subsurface Weight", "Subsurface"), 0.14)
    _set(bsdf, "Subsurface Radius", (0.08, 0.14, 0.05))
    for attr, val in (("blend_method", "CLIP"), ("alpha_threshold", 0.5),
                      ("surface_render_method", "DITHERED"),
                      ("use_backface_culling", False)):
        try:
            setattr(mat, attr, val)
        except (AttributeError, TypeError):
            pass


def _build_grass_card(mat):
    """Alpha-clipped grass blade card; per-face attrs: tint (0..1 hue/value
    jitter), dry (0|1 → yellowed). Double-sided by default."""
    nt, bsdf = _reset(mat, "#5f8a3e", 1.0)
    ln = nt.links.new
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = _grass_card_image()
    tex.extension = "EXTEND"
    tex.location = (-1200, 60)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-1400, 60)
    ln(tc.outputs["UV"], tex.inputs["Vector"])

    at = nt.nodes.new("ShaderNodeAttribute")
    at.attribute_name = "tint"
    at.attribute_type = "GEOMETRY"
    at.location = (-1200, -260)
    ad = nt.nodes.new("ShaderNodeAttribute")
    ad.attribute_name = "dry"
    ad.attribute_type = "GEOMETRY"
    ad.location = (-1200, -460)
    # instance colour = lush ↔ dry by "dry", value-jittered by "tint"
    dmix = _mix(nt, "RGBA", "MIX", (-940, -300))
    dmix.label = "lush / dry"
    ln(ad.outputs["Fac"], _in(dmix, "Factor_Float"))
    _in(dmix, "A_Color").default_value = _hex_rgba("#9cc46a")
    _in(dmix, "B_Color").default_value = _hex_rgba("#d3cc84")
    jit = nt.nodes.new("ShaderNodeMapRange")
    jit.location = (-940, -120)
    _set(jit, "From Min", 0.0)
    _set(jit, "From Max", 1.0)
    _set(jit, "To Min", 0.82)
    _set(jit, "To Max", 1.18)
    ln(at.outputs["Fac"], _in(jit, "Value"))
    vmul = _mix(nt, "RGBA", "MULTIPLY", (-700, -220))
    vmul.label = "tint value jitter"
    _in(vmul, "Factor_Float").default_value = 1.0
    ln(_outp(dmix, "Result_Color"), _in(vmul, "A_Color"))
    gray = nt.nodes.new("ShaderNodeCombineColor")
    gray.location = (-820, -420)
    for ch in ("Red", "Green", "Blue"):
        ln(_outp(jit, "Result"), gray.inputs[ch])
    ln(gray.outputs["Color"], _in(vmul, "B_Color"))
    tintmul = _mix(nt, "RGBA", "MULTIPLY", (-460, 40))
    tintmul.label = "card × instance colour"
    _in(tintmul, "Factor_Float").default_value = 1.0
    ln(tex.outputs["Color"], _in(tintmul, "A_Color"))
    ln(_outp(vmul, "Result_Color"), _in(tintmul, "B_Color"))
    ln(_outp(tintmul, "Result_Color"), bsdf.inputs["Base Color"])

    # hard alpha cutout (binary works in EEVEE dithered, Cycles and exports)
    cut = _math(nt, "GREATER_THAN", tex.outputs["Alpha"], 0.4, (-460, -200))
    cut.label = "alpha clip 0.4"
    ln(cut.outputs[0], bsdf.inputs["Alpha"])
    for attr, val in (("blend_method", "CLIP"), ("alpha_threshold", 0.4),
                      ("surface_render_method", "DITHERED")):
        try:
            setattr(mat, attr, val)
        except (AttributeError, TypeError):
            pass  # renderer/version-dependent knobs — the Alpha socket rules


# ---- registry -----------------------------------------------------------------
# SPEC.md fixed vocabulary + lamp_head/sign_red/sign_white/landmark_steel.

MATERIALS = {
    "asphalt":        ("Asphalt",         _mottled("#232427", 0.90, var=0.06, scale=0.08, detail=6, rough_var=0.05, macro=0.22, wet=True)),
    "asphalt_old":    ("Asphalt (worn)",  _mottled("#2c2c2e", 0.92, var=0.11, scale=0.08, detail=6, rough_var=0.05, macro=0.24, wet=True)),
    # EN-1436 in-service road paint, NOT #ffffff — fresh white is the single
    # most obvious tell on a procedural road (PLAN §7 item 1.3)
    "marking_white":  ("Marking white",   _marking("#96948c", 0.75)),
    "marking_yellow": ("Marking yellow",  _marking("#c4a63c", 0.75)),
    "curb":           ("Curb",            _plain("#a8a49c", 0.85)),
    "sidewalk":       ("Sidewalk slabs",  _bricks("#9b968c", "#7e7a72", row=1.2, width=1.2, rough=0.90, offset=0.0)),
    "paver":          ("Pavers",          _bricks("#8a857c", "#6e6a62", row=0.45, width=0.9, rough=0.90, offset=0.5)),
    "gravel":         ("Gravel",          _mottled("#8a8478", 0.95, var=0.12, scale=0.5, detail=5)),
    "building_wall":  ("Facade",          _build_wall),
    "building_wall_brick": ("Facade brick", lambda mat: _build_wall(mat, base="brick")),
    "building_panel": ("Facade panel",    lambda mat: _build_wall(mat, base="panel")),
    "curtain_wall":   ("Curtain wall",    _build_curtain),
    "storefront":     ("Storefront glass", _build_storefront),
    "building_glass": ("Facade glass",    _plain("#22303a", 0.10, metal=0.5)),
    "roof_flat":      ("Roof flat",       _mottled("#4a4a4c", 0.95, var=0.06, scale=0.15, detail=4)),
    "roof_tile":      ("Roof tiles",      _bricks("#9a5843", "#7c4335", row=0.35, width=0.7, rough=0.80, offset=0.5, coords="Object")),
    "roof_metal":     ("Roof metal",      _plain("#6a7075", 0.40, metal=0.6)),
    "roof_dome":      ("Roof dome",       _plain("#4f7a68", 0.45, metal=0.6)),
    "water":          ("Water",           _build_water),
    "grass":          ("Grass",           _mottled("#46602c", 1.0, var=0.10, scale=0.15, detail=4)),
    "forest_floor":   ("Forest floor",    _mottled("#35471f", 1.0, var=0.10, scale=0.15, detail=4)),
    "sand":           ("Sand",            _mottled("#cbb98a", 1.0, var=0.05, scale=0.3, detail=3)),
    "terrain":        ("Terrain splat",   _build_terrain),
    "bark":           ("Bark",            _plain("#4a3626", 0.90)),
    "leaves":         ("Leaves",          _mottled("#3c6023", 0.70, scale=0.5, detail=3, lo="#35571f", hi="#476b26")),
    "metal":          ("Metal",           _plain("#8b8f93", 0.55, metal=0.6)),
    "metal_dark":     ("Metal dark",      _plain("#3a3d40", 0.50, metal=0.7)),
    "wood":           ("Wood",            _plain("#7a5a38", 0.80)),
    "concrete":       ("Concrete",        _plain("#8f8d88", 0.90)),
    "stone":          ("Stone",           _plain("#b8a883", 0.92)),
    # beyond the SPEC vocabulary (props + landmarks + vegetation):
    # road decals (decals.py) — the small-scale mess a real carriageway has
    "road_patch":     ("Asphalt patch",   _mottled("#37383c", 0.94, var=0.09, scale=0.35, detail=5, rough_var=0.05, macro=0.10, wet=True)),
    "tar_seam":       ("Tar seam",        _mottled("#141416", 0.62, var=0.10, scale=1.2, detail=4, rough_var=0.08, wet=True)),
    "manhole":        ("Manhole cover",   _build_manhole),
    "tyre_scuff":     ("Tyre scuff",      _mottled("#191a1c", 0.80, var=0.10, scale=0.8, detail=4, wet=True)),
    "lamp_head":      ("Lamp head",       _build_lamp_head),
    "sign_red":       ("Sign red",        _plain("#b71c1c", 0.50)),
    "sign_white":     ("Sign white",      _plain("#f5f5f2", 0.50)),
    "landmark_steel": ("Landmark steel",  _plain("#9a9ea3", 0.55, metal=0.45)),
    "grass_card":     ("Grass card",      _build_grass_card),
    "leaf_card":      ("Leaf card",       _build_leaf_card),
    # ground-floor retail (shopfronts.py) — what makes a street read as occupied
    "shop_glass":     ("Shop glazing",    _build_shop_glass),
    "shop_frame":     ("Shop frame",      _plain("#3f4a3c", 0.72)),
    "shop_pier":      ("Shop pilaster",   _mottled("#c9c2b4", 0.86, var=0.05, scale=0.4, detail=3)),
    "signboard":      ("Shop signboard",  _mottled("#5a4632", 0.66, var=0.10, scale=0.5, detail=3)),
    "shop_light":     ("Shop interior",   _build_shop_light),
    "neon":           ("Neon tube",       _build_neon),
    # awning fabrics: a library, so neighbouring shops differ
    "awning":         ("Awning canvas",   _mottled("#c9bda4", 0.88, var=0.06, scale=0.6, detail=3)),
    "awning_red":     ("Awning red",      _awning("#a5342b", "#f0e6d2")),
    "awning_green":   ("Awning green",    _awning("#2f6042", "#f0e6d2")),
    "awning_ochre":   ("Awning ochre",    _awning("#b8862f", "#3c3a36")),
    # ---- trade palette (shopfronts.TRADES) ----------------------------------
    # A street of identical bays reads as one repeated asset however good that
    # asset is, and the single strongest cue that two shops are DIFFERENT shops
    # is the fascia colour — it is the largest flat area on the frontage and the
    # first thing the eye lands on. These are the historic signwriting colours a
    # European old town actually uses: deep saturated grounds for lettering to
    # sit on, never bright primaries.
    "fascia_cream":   ("Fascia cream",    _mottled("#d8cdb2", 0.70, var=0.06, scale=0.5, detail=3)),
    "fascia_red":     ("Fascia oxblood",  _mottled("#6e2229", 0.66, var=0.08, scale=0.5, detail=3)),
    "fascia_navy":    ("Fascia navy",     _mottled("#25384f", 0.66, var=0.07, scale=0.5, detail=3)),
    "fascia_green":   ("Fascia green",    _mottled("#1f5137", 0.66, var=0.07, scale=0.5, detail=3)),
    "fascia_yellow":  ("Fascia ochre",    _mottled("#b98726", 0.68, var=0.08, scale=0.5, detail=3)),
    "fascia_black":   ("Fascia black",    _mottled("#20211f", 0.58, var=0.05, scale=0.5, detail=3)),
    "fascia_teal":    ("Fascia teal",     _mottled("#1d4b4e", 0.66, var=0.07, scale=0.5, detail=3)),
    "fascia_maroon":  ("Fascia maroon",   _mottled("#4a2230", 0.66, var=0.07, scale=0.5, detail=3)),
    "fascia_olive":   ("Fascia olive",    _mottled("#4c4a2a", 0.68, var=0.08, scale=0.5, detail=3)),
    "fascia_grey":    ("Fascia grey",     _mottled("#5b5f60", 0.68, var=0.06, scale=0.5, detail=3)),
    # joinery: the frame colour a trade paints its shopfront timber
    "frame_timber":   ("Frame timber",    _mottled("#6b4a2c", 0.68, var=0.09, scale=0.8, detail=4)),
    "frame_dark":     ("Frame dark",      _plain("#2a2b28", 0.66)),
    "frame_navy":     ("Frame navy",      _plain("#22303f", 0.66)),
    "frame_white":    ("Frame white",     _mottled("#dcd8cf", 0.74, var=0.04, scale=0.6, detail=3)),
    # stall riser: the solid base under the glazing, and a real trade signal —
    # a butcher tiles it so it can be hosed down, a bank faces it in stone
    "riser_tile":     ("Riser glazed tile", _tile_riser("#e8e6df", "#b9b4a6")),
    "riser_stone":    ("Riser stone",     _mottled("#a8a29a", 0.80, var=0.07, scale=0.35, detail=4)),
    "riser_timber":   ("Riser timber",    _mottled("#4f3826", 0.70, var=0.10, scale=0.9, detail=4)),
    # goods seen through the glass: bread, books, produce, cloth. Distinct
    # albedo is enough at street distance — what matters is that the interiors
    # are not all the same cream shelf.
    "goods_bread":    ("Goods bread",     _mottled("#c08b4a", 0.82, var=0.14, scale=2.5, detail=5)),
    "goods_books":    ("Goods books",     _mottled("#7a4436", 0.80, var=0.20, scale=3.0, detail=5)),
    "goods_produce":  ("Goods produce",   _mottled("#4f7a35", 0.78, var=0.24, scale=3.0, detail=5)),
    "goods_cloth":    ("Goods cloth",     _mottled("#8e7f93", 0.84, var=0.16, scale=2.0, detail=4)),
    "goods_meat":     ("Goods meat",      _mottled("#9c4a4a", 0.74, var=0.16, scale=2.5, detail=5)),
    "pharma_cross":   ("Pharmacy cross",  _build_pharma_cross),
    # printed advertisement artwork (generated, shipped in assets/posters)
    "poster_a":       ("Poster coffee",   _poster("poster_a.jpg")),
    "poster_b":       ("Poster theatre",  _poster("poster_b.jpg")),
    "poster_c":       ("Poster brewery",  _poster("poster_c.jpg")),
    "poster_d":       ("Poster fashion",  _poster("poster_d.jpg")),
}


# ---- public API ---------------------------------------------------------------

def _tint(mat, hexcol):
    """Retint Base Color (painted steel etc.). Unlinked socket → set directly;
    node-driven colour → route through a Mix so procedural variation survives."""
    rgba = _hex_rgba(hexcol)
    bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    base = bsdf.inputs["Base Color"]
    if base.is_linked:
        src = base.links[0].from_socket
        mx = _mix(nt=mat.node_tree, data_type="RGBA", blend="MIX",
                  loc=(bsdf.location[0] - 220, bsdf.location[1] + 260))
        mx.label = "tint override"
        _in(mx, "Factor_Float").default_value = 0.85
        mat.node_tree.links.new(src, _in(mx, "A_Color"))
        _in(mx, "B_Color").default_value = rgba
        mat.node_tree.links.new(_outp(mx, "Result_Color"), base)
    else:
        base.default_value = rgba
    mat.diffuse_color = rgba


def _resolve_builder(key):
    """(builder, textured?) — photo builder when its maps are cached."""
    _display, builder = MATERIALS[key]
    if key in _PHOTO_SPECS and key in _TEXTURES:
        return _photo_builder(key, _PHOTO_SPECS[key]), True
    if key == "building_wall" and "building_wall" in _TEXTURES:
        photo = _TEXTURES["building_wall"]
        return (lambda mat: _build_wall(mat, photo=photo, base="plaster")), True
    if key == "building_wall_brick" and "building_brick" in _TEXTURES:
        photo = _TEXTURES["building_brick"]
        return (lambda mat: _build_wall(mat, photo=photo, base="brick")), True
    if key == "terrain" and "terrain" in _TEXTURES:
        photo = {"grass": _TEXTURES["terrain"],
                 "rock": _TEXTURES.get("terrain_rock")}
        return (lambda mat: _build_terrain(mat, photo=photo)), True
    return builder, False


def get(key, color=None):
    """Material for a vocabulary key, cached as "CB <key>" (rebuilt if the
    datablock exists but lost its Principled graph). color="#rrggbb" returns a
    tinted variant cached as "CB <key> <hex>". When photo textures are active
    (set_textures) the textured variant is cached separately as "CB <key> T"
    so texture-on/off rebuilds never collide."""
    if key not in MATERIALS:
        raise KeyError(f"matlib: unknown material key {key!r}")
    builder, textured = _resolve_builder(key)
    name = (f"CB {key}" + (" T" if textured else "")
            + (f" {_norm_hex(color)}" if color else ""))
    stamp = look_key()
    mat = bpy.data.materials.get(name)
    if (mat is not None and mat.node_tree is not None
            and any(n.type == "BSDF_PRINCIPLED" for n in mat.node_tree.nodes)
            and mat.get("cb_look") == stamp):
        return mat
    if mat is None:
        mat = bpy.data.materials.new(name)
    builder(mat)
    if color:
        _tint(mat, _norm_hex(color))
    mat["cb_look"] = stamp   # rebuild when the look dials move (see look_key)
    return mat


# ---- self-test (run inside Blender: blender -b --factory-startup --python matlib.py)

if __name__ == "__main__":
    SPEC_KEYS = {
        "asphalt", "asphalt_old", "marking_white", "marking_yellow", "curb",
        "sidewalk", "paver", "gravel", "building_wall", "building_glass",
        "roof_flat", "roof_tile", "roof_metal", "water", "grass", "forest_floor",
        "sand", "terrain", "bark", "leaves", "metal", "metal_dark", "wood",
        "concrete", "stone",
        # Buildings v3 facade families + dome
        "building_wall_brick", "building_panel", "curtain_wall", "storefront",
        "roof_dome",
    }
    EXTRA_KEYS = {"lamp_head", "sign_red", "sign_white", "landmark_steel",
                  "grass_card", "leaf_card",
                  # v0.9 road decals
                  "road_patch", "tar_seam", "manhole", "tyre_scuff",
                  # shopfronts: cavity shell, glazing, lit interior and signage
                  "shop_glass", "shop_light", "shop_frame", "shop_pier",
                  "signboard", "neon",
                  # awning fabrics and poster artwork are libraries picked per
                  # shop by hash, so every variant must be declared here
                  "awning", "awning_red", "awning_green", "awning_ochre",
                  # trade palette (shopfronts.TRADES)
                  "fascia_cream", "fascia_red", "fascia_navy", "fascia_green",
                  "fascia_yellow", "fascia_black", "fascia_teal",
                  "fascia_maroon", "fascia_olive", "fascia_grey",
                  "frame_timber", "frame_dark", "frame_navy", "frame_white",
                  "riser_tile", "riser_stone", "riser_timber",
                  "goods_bread", "goods_books", "goods_produce",
                  "goods_cloth", "goods_meat", "pharma_cross",
                  "poster_a", "poster_b", "poster_c", "poster_d"}
    assert set(MATERIALS) == SPEC_KEYS | EXTRA_KEYS, sorted(set(MATERIALS) ^ (SPEC_KEYS | EXTRA_KEYS))

    def principled(m):
        ns = [n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"]
        assert len(ns) == 1, f"{m.name}: {len(ns)} Principled nodes"
        return ns[0]

    for key, (display, _b) in MATERIALS.items():
        m = get(key)
        assert m.name == f"CB {key}"
        assert display
        assert m.node_tree is not None, key
        b = principled(m)
        # exact socket names present on this Blender build
        for sname in ("Base Color", "Roughness", "Metallic", "IOR",
                      "Emission Color", "Emission Strength", "Normal"):
            assert sname in b.inputs, f"{key}: Principled missing socket {sname}"
        out = next(n for n in m.node_tree.nodes if n.type == "OUTPUT_MATERIAL")
        assert out.inputs["Surface"].is_linked, key
        # viewport colour: finite, in range, not the factory default grey
        dc = tuple(m.diffuse_color)
        assert len(dc) == 4 and all(math.isfinite(c) and 0.0 <= c <= 1.0 for c in dc), key
        assert dc[:3] != (0.8, 0.8, 0.8), f"{key}: diffuse_color left at default"

    # caching: identity, and rebuild when the graph was destroyed
    assert get("asphalt") is get("asphalt")
    g = get("grass")
    g.node_tree.nodes.clear()
    g2 = get("grass")
    assert g2 is g and any(n.type == "BSDF_PRINCIPLED" for n in g2.node_tree.nodes)

    # facade invariants (all three wall families share the window-grid core)
    for wkey in ("building_wall", "building_wall_brick", "building_panel"):
        w = get(wkey)
        wb = principled(w)
        attrs = [n for n in w.node_tree.nodes if n.type == "ATTRIBUTE"]
        assert any(n.attribute_name == "tint" for n in attrs), f"{wkey} lacks tint"
        assert wb.inputs["Base Color"].is_linked, wkey
        assert wb.inputs["Roughness"].is_linked, wkey
        assert wb.inputs["Emission Strength"].is_linked, f"{wkey} lit windows"
        assert any(n.type == "TEX_WHITE_NOISE" for n in w.node_tree.nodes), wkey
        ramps = [n for n in w.node_tree.nodes if n.type == "VALTORGB"]
        assert any(len(n.color_ramp.elements) == 5 for n in ramps), \
            f"{wkey}: 5-colour palette missing"
    # brick family carries metre-true courses (procedural fallback path)
    wbrick = get("building_wall_brick")
    if not any(n.type == "TEX_IMAGE" for n in wbrick.node_tree.nodes):
        br = next(n for n in wbrick.node_tree.nodes if n.type == "TEX_BRICK")
        assert abs(br.inputs["Row Height"].default_value - 0.083) < 1e-6

    # curtain wall: mullion grid + lit cells, no plaster palette
    cw = get("curtain_wall")
    cwb = principled(cw)
    assert cwb.inputs["Base Color"].is_linked and cwb.inputs["Metallic"].is_linked
    assert cwb.inputs["Emission Strength"].is_linked, "curtain wall lit cells"
    assert any(n.type == "TEX_WHITE_NOISE" for n in cw.node_tree.nodes)

    # storefront: mullioned dark glass
    sf = principled(get("storefront"))
    assert sf.inputs["Base Color"].is_linked and sf.inputs["Roughness"].is_linked

    # grass card: generated+packed alpha image, Alpha socket driven, attrs wired
    gc = get("grass_card")
    gcb = principled(gc)
    assert gcb.inputs["Alpha"].is_linked, "grass card alpha clip missing"
    tex_nodes = [n for n in gc.node_tree.nodes if n.type == "TEX_IMAGE"]
    assert tex_nodes and tex_nodes[0].image.name == "CB grass_card"
    assert tex_nodes[0].image.size[0] == 256
    gc_attrs = {n.attribute_name for n in gc.node_tree.nodes if n.type == "ATTRIBUTE"}
    assert gc_attrs == {"tint", "dry"}, gc_attrs
    # image really carries painted blades: some pixels opaque, some transparent
    _px = list(tex_nodes[0].image.pixels)
    _alpha = _px[3::4]
    _n_on = sum(1 for a in _alpha if a > 0.5)
    assert 0.05 * len(_alpha) < _n_on < 0.9 * len(_alpha), _n_on

    # leaf card: generated+packed alpha cluster, clip wired, both attrs used
    lc = get("leaf_card")
    lcb = principled(lc)
    assert lcb.inputs["Alpha"].is_linked, "leaf card alpha clip missing"
    lt = [n for n in lc.node_tree.nodes if n.type == "TEX_IMAGE"]
    assert lt and lt[0].image.name == _LEAF_CARD_IMG
    assert lt[0].image.size[0] == 256
    assert {n.attribute_name for n in lc.node_tree.nodes
            if n.type == "ATTRIBUTE"} == {"tint", "dry"}
    _lpx = list(lt[0].image.pixels)[3::4]
    _lon = sum(1 for a in _lpx if a > 0.5)
    # a cluster, not a solid square and not empty
    assert 0.10 * len(_lpx) < _lon < 0.80 * len(_lpx), _lon
    assert lc.use_backface_culling is False, "foliage cards must be two-sided"

    # brick materials carry metre-true rows
    for key, row in (("sidewalk", 1.2), ("paver", 0.45), ("roof_tile", 0.35)):
        m = get(key)
        br = next(n for n in m.node_tree.nodes if n.type == "TEX_BRICK")
        assert abs(br.inputs["Row Height"].default_value - row) < 1e-6, key
        assert abs(br.inputs["Scale"].default_value - 1.0) < 1e-6, key

    # water: rippled normal + water IOR
    wa = get("water")
    wab = principled(wa)
    assert wab.inputs["Normal"].is_linked, "water bump not wired"
    assert abs(wab.inputs["IOR"].default_value - 1.33) < 1e-3

    # terrain: rock attribute drives the splat
    t = get("terrain")
    assert any(n.type == "ATTRIBUTE" and n.attribute_name == "rock"
               for n in t.node_tree.nodes)

    # lamp head glows
    lh = principled(get("lamp_head"))
    assert abs(lh.inputs["Emission Strength"].default_value - 3.0) < 1e-6

    # tint variants: unlinked base → direct colour; separate cache entry
    ls = get("landmark_steel", color="#C0362C")
    assert ls.name == "CB landmark_steel #c0362c"
    assert ls is not get("landmark_steel")
    assert ls is get("landmark_steel", color="#c0362c")  # normalised cache hit
    got = tuple(principled(ls).inputs["Base Color"].default_value)[:3]
    want = _hex_rgba("#c0362c")[:3]
    assert all(abs(a - b) < 1e-5 for a, b in zip(got, want))
    # tint on a node-driven colour inserts a Mix and keeps the link
    tw = get("building_wall", color="#ff0000")
    twb = principled(tw)
    assert twb.inputs["Base Color"].is_linked
    assert any(n.type == "MIX" and n.label == "tint override" for n in tw.node_tree.nodes)

    # ---- v0.9 look layers ------------------------------------------------------
    # macro variation must reach every ground surface (kills texture tiling)
    set_look(macro=1.0, wetness=0.0, wear=1.0)
    for key in ("asphalt", "asphalt_old", "marking_white", "manhole"):
        m = get(key)
        labels = {n.label for n in m.node_tree.nodes}
        assert "macro variation" in labels, f"{key} has no macro variation"
    # dry is the default and must leave roughness alone
    dry = get("asphalt")
    assert not any(n.label == "puddle mask" for n in dry.node_tree.nodes)

    # moving a dial must invalidate the cache in place — no manual purge
    set_look(wetness=0.8)
    wetm = get("asphalt")
    assert wetm is dry, "expected the SAME datablock, rebuilt"
    assert wetm.get("cb_look") == look_key()
    pud = [n for n in wetm.node_tree.nodes if n.label == "puddle mask"]
    assert pud, "wetness dial did not add a puddle mask"
    wb = principled(wetm)
    assert wb.inputs["Roughness"].is_linked
    rmix = wb.inputs["Roughness"].links[0].from_node
    assert rmix.label == "rough: dry / wet", rmix.label
    assert abs(_in(rmix, "B_Float").default_value - 0.055) < 1e-6
    assert abs(wb.inputs["IOR"].default_value - 1.42) < 1e-6
    assert any(n.label == "wet darkening" for n in wetm.node_tree.nodes)
    # markings get the same treatment (wet paint is glossier than wet asphalt)
    assert any(n.label == "puddle mask" for n in get("marking_white").node_tree.nodes)

    # dry again → the puddle mask must GO (not linger from the wet build)
    set_look(wetness=0.0)
    assert not any(n.label == "puddle mask"
                   for n in get("asphalt").node_tree.nodes)

    # wear dial scales paint erosion; 0 disables it entirely
    set_look(wear=0.0)
    er = next(n for n in get("marking_white").node_tree.nodes
              if n.label == "paint erosion")
    assert abs(_in(er, "To Max").default_value) < 1e-9, "wear=0 must not erode"
    set_look(wear=1.0)
    er = next(n for n in get("marking_white").node_tree.nodes
              if n.label == "paint erosion")
    assert abs(_in(er, "To Max").default_value - 0.45) < 1e-6  # float32 socket

    # macro=0 turns the whole layer off (a clean-look preset stays clean)
    set_look(macro=0.0)
    assert not any(n.label == "macro variation"
                   for n in get("asphalt").node_tree.nodes)
    set_look(macro=1.0, wetness=0.0, wear=1.0)
    assert any(n.label == "macro variation"
               for n in get("asphalt").node_tree.nodes)

    # paint is in-service grey-white, never #ffffff
    lum = max(_hex_rgba("#96948c")[:3])
    assert lum < 0.35, "EN-1436 paint must not be blown out"

    # Every near-horizontal GROUND material needs a roughness floor. Without
    # one, a photo roughness map's low values Fresnel-mirror the sky at the
    # grazing angles a 1.6 m driver camera sees, and the surface renders as a
    # bright white stripe (this shipped on the tree-lawn once — don't again).
    GROUND = ("asphalt", "asphalt_old", "sidewalk", "paver", "curb", "concrete",
              "stone", "grass", "forest_floor", "gravel")
    for key in GROUND:
        spec = _PHOTO_SPECS[key]
        assert spec.get("rough_min", 0.0) >= 0.6, \
            f"{key}: no roughness floor ({spec.get('rough_min')})"

    print(f"matlib self-test OK — {len(MATERIALS)} materials on Blender "
          f"{bpy.app.version_string}")
