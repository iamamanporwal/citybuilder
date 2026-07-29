"""Ground-floor retail: shopfronts, signage and pavement clutter.

WHERE retail goes is taken from OSM, not guessed per street. overpass.py now
fetches shop=* and food/retail amenity=* as graph["pois"]; each POI is matched
to the nearest STREET-FACING facade edge of a building. Measured on Prague
Staré Město r=500 (1216 POIs, 1137 buildings): 98 % of POIs match a facade
within 12 m, and only 6.5 % of facade edges receive retail — so dense old-town
streets fill up while everything else stays plain, with no magic threshold.

Three placement tiers (spec: POI + densify + fallback):
  1. POI       — a facade with one POI gets one unit at the POI.
  2. densify   — a facade with >= DENSIFY_POIS POIs is a shopping frontage, so
                 its whole ground floor is filled with units.
  3. fallback  — a facade with NO POI within FALLBACK_BLIND_R, fronting a
                 pedestrian/living_street, gets sparse units. This is the only
                 inferred tier and exists for cities mapped less richly than
                 Prague; it never fires where POI data is present.

Pure geometry (no bpy). Z-up, metres, world space.
"""
import math

try:
    from . import geom
except ImportError:  # direct `python3 shopfronts.py` execution
    import geom

# --- unit sizing ---------------------------------------------------------------
UNIT_W = 6.0                # target shopfront width (m)
UNIT_W_MIN = 3.2            # never emit a unit narrower than this
GROUND_H_MAX = 4.2          # ground-floor storey height cap
GROUND_H_FRAC = 0.5         # ...and never more than half the building height
PIER_W = 0.45               # pilaster between neighbouring units
PIER_PROJ = 0.06            # pilaster projection from the wall plane
SILL_H = 0.35               # stall riser below the glazing
GLASS_H_MAX = 2.35          # glazing height cap
FASCIA_H = 0.62             # signboard band above the glazing
FASCIA_PROJ = 0.10
HEAD_H = 0.16               # lintel band between the glazing head and fascia
# The shop CAVITY is built as a box standing proud of the facade, not cut into
# it: nothing opens the building wall (walls come from roofs.build_building as
# solid faces), so anything recessed behind the wall plane is simply invisible.
# Projecting the glazing forward instead gives a real, visible cavity of
# CAVITY_D depth — you look through the glass at a lit back wall with shelves,
# which is what makes a unit read as a shop rather than a painted panel.
CAVITY_D = 0.62             # glass plane stands this far out; cavity is this deep
MULLION_W = 0.09            # glazing bar width
MULLION_EVERY = 1.7         # a vertical bar roughly every N metres of frontage
TRANSOM_H = 0.10            # horizontal glazing bar near the top of the pane
BACK_OFF = 0.06             # lit back wall sits just off the wall plane
FRAME_PROJ = 0.10           # jamb/head surround projects past the glass
SHELF_N = 2                 # shelves of goods inside the cavity
SHELF_T = 0.07

# ---- surface separation ------------------------------------------------------
# Nothing here may share a plane with anything else. build.py plans shopfronts
# on the SAME BUILDING_INSET ring that roofs.build_building extrudes the walls
# from, so out0=0.0 is not "against the wall" — it IS the wall plane, and a rear
# face there is exactly coplanar with the facade, opaque against opaque. Every
# wall-mounted box used to start at 0.0: that was 30 faces per 4 units fighting
# the facade for pixels at driver eye height, which is what reads as "the
# building textures flicker" when the camera moves. Same story for the
# horizontal planes where two stacked prisms merely touched (riser top ==
# cavity floor, head top == fascia bottom, pilaster top == fascia top).
# Wall-mounted boxes start BEHIND the facade, not against it and not floating
# just off it. Behind is the one place a rear face is free: the module already
# relies on "anything recessed behind the wall plane is simply invisible", so a
# face 3 cm in is hidden by the wall itself and can never contest a pixel.
# Standing them a few mm PROUD instead only moves the problem — then every rear
# face shares one new plane with every other, and a slot opens at grazing angles.
WALL_EMBED = 0.03
PLANE_SEP = 0.012      # minimum gap between two otherwise-coincident planes
STACK_LAP = 0.02       # stacked solids interpenetrate by this instead of
                       # abutting: touching prisms share a plane, overlapping
                       # ones share nothing, and a few mm of overlap leaves no
                       # slot for daylight to show through
GROUND_SINK = 0.015    # ground-contact boxes start below grade, so their
                       # undersides are not coplanar with the pavement

# --- attached signage ----------------------------------------------------------
BLADE_EVERY = 3             # 1 in N units gets a projecting blade sign
BLADE_W, BLADE_H, BLADE_T = 0.85, 0.62, 0.07
BLADE_Z = 3.05              # above head height
BLADE_ARM = 0.30            # bracket length off the wall
PANEL_EVERY = 4             # 1 in N units gets a flat wall advertisement panel
PANEL_W, PANEL_H, PANEL_T = 0.80, 1.10, 0.05
AWNING_EVERY = 3            # 1 in N units gets a fabric awning
AWNING_PROJ = 1.15
AWNING_DROP = 0.42

# --- placement -----------------------------------------------------------------
POI_MAX_D = 12.0            # POI must be this close to a facade to attach
STREET_NEAR = 22.0          # facade counts as street-facing within this of a road
STREET_PROBE = 2.5          # probe this far along the outward normal
STREET_COS = 0.5            # ...and the road must lie within 60 deg of straight ahead
DENSIFY_POIS = 2            # >= this many POIs on one facade -> fill it
FALLBACK_BLIND_R = 150.0    # "no POI data around here" radius
FALLBACK_EVERY = 2          # fallback fills every Nth bay only
EDGE_MIN_L = 3.4            # ignore facade edges shorter than one unit

NEON_EVERY = 5              # 1 in N units gets a neon tube under the fascia
NEON_H = 0.09
NEON_PROJ = 0.05            # how far the tube stands off the signboard face

# --- trade fittings ------------------------------------------------------------
GRILLE_EVERY = 0.55        # bar spacing for a security grille (vs MULLION_EVERY)
DOOR_W = 1.05              # clear width of an entrance door
DOOR_SET = 0.20            # how far back in the cavity the leaf stands. NOT
                           # BACK_OFF + 0.10, which is where the shelving sits:
                           # the leaf's rear face would share that plane.
DOOR_HEAD_DROP = 0.22      # door head sits this far below the glazing head
DOOR_PANEL_Z = 1.05        # glazed upper panel starts here above the threshold
GOODS_H = 0.20             # height of the goods block sitting on a shelf
TRADE_BLADE_W = 0.62       # projecting trade sign (pharmacy cross) plate size
TRADE_BLADE_ARM = 0.34

MAT_GLASS = "shop_glass"
MAT_LIGHT = "shop_light"     # emissive back wall of the cavity, seen through glass
MAT_BOARD = "signboard"
# Awning fabrics + poster artwork are LIBRARIES, picked per shop by hash: the
# point of the variety is that neighbouring units differ, which one material
# cannot give however good it is.
MAT_AWNINGS = ("awning", "awning_red", "awning_green", "awning_ochre")
MAT_POSTERS = ("poster_a", "poster_b", "poster_c", "poster_d")
MAT_NEON = "neon"
MAT_FRAME = "shop_frame"
MAT_PIER = "shop_pier"       # painted plaster pilaster between units

# ============================================================================
# Trades
# ============================================================================
# A street of identical bays reads as one repeated asset however good the asset
# is, and v2 varied only the awning fabric and the sign text — so every unit
# still looked like the same cafe. WHAT a shop sells is already known: it comes
# from the OSM shop=/amenity= tag on the POI the unit was placed from, and it is
# sitting unused in unit["kind"].
#
# Each recipe changes the things an actual passer-by uses to tell one trade from
# another, in rough order of how far away they read:
#   fascia  — the largest flat area on the frontage, so the strongest signal
#   frame   — the painted joinery around the glass
#   riser   — the solid base: tiled for a butcher, stone for a jeweller
#   goods   — what is visible through the glass instead of two bare shelves
#   door    — a real recessed entrance beside the display window
#   blade   — a projecting trade sign (the pharmacy cross is the classic)
#   shelves — how the interior is stocked; a boutique hangs, a baker stacks
TRADE_DEFAULT = {"fascia": "signboard", "frame": MAT_FRAME, "riser": MAT_PIER,
                 "goods": None, "door": False, "blade": None, "shelves": 2,
                 "grille": False}
TRADES = {
    "bakery":      {"fascia": "fascia_cream",  "frame": "frame_timber",
                    "riser": "riser_tile",   "goods": "goods_bread",
                    "door": True,  "shelves": 3},
    "butcher":     {"fascia": "fascia_red",    "frame": "frame_white",
                    "riser": "riser_tile",   "goods": "goods_meat",
                    "door": True,  "shelves": 2},
    "books":       {"fascia": "fascia_navy",   "frame": "frame_dark",
                    "riser": "riser_stone",  "goods": "goods_books",
                    "door": True,  "shelves": 4},
    "pharmacy":    {"fascia": "fascia_green",  "frame": "frame_white",
                    "riser": "riser_tile",   "goods": "goods_cloth",
                    "door": True,  "blade": "pharma_cross", "shelves": 3},
    "greengrocer": {"fascia": "fascia_yellow", "frame": "frame_timber",
                    "riser": "riser_timber", "goods": "goods_produce",
                    "door": False, "shelves": 3},
    "cafe":        {"fascia": "fascia_maroon", "frame": "frame_timber",
                    "riser": "riser_timber", "goods": None,
                    "door": True,  "shelves": 1},
    "jewelry":     {"fascia": "fascia_black",  "frame": "frame_dark",
                    "riser": "riser_stone",  "goods": "goods_cloth",
                    "door": False, "grille": True, "shelves": 1},
    "bar":         {"fascia": "fascia_olive",  "frame": "frame_dark",
                    "riser": "riser_timber", "goods": None,
                    "door": True,  "blade": "signboard", "shelves": 1},
    "clothes":     {"fascia": "fascia_grey",   "frame": "frame_white",
                    "riser": "riser_stone",  "goods": "goods_cloth",
                    "door": True,  "shelves": 0},
    "supermarket": {"fascia": "fascia_teal",   "frame": "frame_white",
                    "riser": "riser_tile",   "goods": "goods_produce",
                    "door": True,  "shelves": 4},
}
# OSM uses many tags per trade; map the long tail onto the ten recipes rather
# than inventing a recipe per tag. Anything unmapped falls back by FAMILY, so a
# fallback-tier unit with no POI at all still varies instead of defaulting to
# one look for the whole city.
TRADE_ALIAS = {
    "pastry": "bakery", "confectionery": "bakery", "chocolate": "bakery",
    "deli": "butcher", "seafood": "butcher", "cheese": "butcher",
    "fishmonger": "butcher", "newsagent": "books", "stationery": "books",
    "books": "books", "chemist": "pharmacy", "optician": "pharmacy",
    "hairdresser": "pharmacy", "beauty": "pharmacy", "florist": "greengrocer",
    "farm": "greengrocer", "restaurant": "cafe", "fast_food": "cafe",
    "ice_cream": "cafe", "pub": "bar", "wine": "bar", "alcohol": "bar",
    "watches": "jewelry", "gift": "jewelry", "art": "jewelry",
    "shoes": "clothes", "boutique": "clothes", "bag": "clothes",
    "convenience": "supermarket", "variety_store": "supermarket",
    "kiosk": "supermarket", "greengrocer": "greengrocer",
}
FAMILY_FALLBACK = {"food": ("cafe", "bakery", "bar"),
                   "retail": ("clothes", "books", "jewelry", "greengrocer"),
                   "service": ("pharmacy", "supermarket")}


def trade_of(unit):
    """Recipe for a unit, from its OSM kind, else deterministically by family."""
    kind = (unit.get("kind") or "").lower()
    key = kind if kind in TRADES else TRADE_ALIAS.get(kind)
    if key is None:
        pool = FAMILY_FALLBACK.get(unit.get("family"), tuple(TRADES))
        seed = (unit.get("bld", 0) * 2654435761 + unit.get("edge", 0) * 40503
                + int(unit.get("t0", 0.0) * 10)) & 0xFFFFFF
        key = pool[int(geom.hash01(seed) * len(pool)) % len(pool)]
    r = dict(TRADE_DEFAULT)
    r.update(TRADES.get(key, {}))
    r["trade"] = key
    return r

_CELL = 25.0


def _grid(points):
    g = {}
    for i, (x, y) in enumerate(points):
        g.setdefault((int(x // _CELL), int(y // _CELL)), []).append(i)
    return g


def _near(g, x, y, rings=1):
    gx, gy = int(x // _CELL), int(y // _CELL)
    out = []
    for dx in range(-rings, rings + 1):
        for dy in range(-rings, rings + 1):
            out.extend(g.get((gx + dx, gy + dy), ()))
    return out


def _outward_sign(ring):
    """+1 if the right-hand normal of each edge points OUT of the ring.

    Right normal of a->b is (dy, -dx), which faces outward for a CCW ring
    (positive signed area) and inward for a CW one.
    """
    return 1.0 if geom.ring_area_signed(ring) > 0.0 else -1.0


def facade_edges(buildings):
    """[(bld_index, edge_index, a, b, length, outward_unit_normal)] for every
    footprint edge long enough to host a shop unit. building:part footprints are
    skipped — they are massing detail on top of an outline already emitted."""
    out = []
    for bi, b in enumerate(buildings):
        # `no_shopfront` is set by the caller for footprints that produced no
        # wall geometry. Without it a unit can be planned against a facade that
        # was never built, and the shopfront ends up freestanding in open
        # ground — visibly a shop with no back.
        if b.get("part") or b.get("no_shopfront"):
            continue
        ring = geom.dedupe_ring(b.get("ring") or [])
        if len(ring) < 3:
            continue
        s = _outward_sign(ring)
        n = len(ring)
        for ei in range(n):
            a, c = ring[ei], ring[(ei + 1) % n]
            dx, dy = c[0] - a[0], c[1] - a[1]
            L = math.hypot(dx, dy)
            if L < EDGE_MIN_L:
                continue
            nx, ny = s * dy / L, -s * dx / L
            out.append((bi, ei, a, c, L, (nx, ny)))
    return out


def _road_segments(roads):
    """[(ax, ay, bx, by, class)] — SEGMENTS, not vertices.

    Road polylines are sparse (a straight street can be two points 60 m apart),
    so measuring to vertices misses the middle of every block entirely.
    """
    segs = []
    for r in roads:
        p = r.get("pts") or []
        cls = r.get("class") or ""
        for i in range(len(p) - 1):
            segs.append((p[i][0], p[i][1], p[i + 1][0], p[i + 1][1], cls))
    return segs


def _seg_grid(segs):
    """Grid the segments by walking each one in _CELL steps, so a long segment
    is registered in every cell it passes through."""
    g = {}
    for i, (ax, ay, bx, by, _c) in enumerate(segs):
        L = math.hypot(bx - ax, by - ay)
        steps = max(1, int(L // _CELL) + 1)
        for k in range(steps + 1):
            t = k / steps
            x, y = ax + (bx - ax) * t, ay + (by - ay) * t
            g.setdefault((int(x // _CELL), int(y // _CELL)), set()).add(i)
    return g


def street_facing(edges, roads):
    """Keep only edges whose OUTWARD side has a road near it.

    Without this a POI inside a block attaches to a courtyard or party wall and
    the shopfront ends up facing a light well.
    Returns {edge_index: nearest_road_class}.
    """
    segs = _road_segments(roads)
    if not segs:
        return {}
    g = _seg_grid(segs)
    rings = max(1, int(STREET_NEAR // _CELL) + 1)
    keep = {}
    for i, (_bi, _ei, a, c, _L, nrm) in enumerate(edges):
        mx, my = (a[0] + c[0]) / 2.0, (a[1] + c[1]) / 2.0
        px, py = mx + nrm[0] * STREET_PROBE, my + nrm[1] * STREET_PROBE
        gx, gy = int(px // _CELL), int(py // _CELL)
        cand = set()
        for dx in range(-rings, rings + 1):
            for dy in range(-rings, rings + 1):
                cand |= g.get((gx + dx, gy + dy), set())
        best, bestd = None, STREET_NEAR
        for k in cand:
            ax, ay, bx, by, cls = segs[k]
            d, cp, _t = geom.seg_point_dist((px, py), (ax, ay), (bx, by))
            if d >= bestd:
                continue
            # The road must be IN FRONT of the facade, not merely nearby: a side
            # wall of a shallow block is close to the street that runs past it,
            # but a shopfront there would face along the street, not onto it.
            vx, vy = cp[0] - mx, cp[1] - my
            vl = math.hypot(vx, vy)
            if vl > 1e-6 and (vx * nrm[0] + vy * nrm[1]) / vl < STREET_COS:
                continue
            best, bestd = cls, d
        if best is not None:
            keep[i] = best
    return keep


def plan(buildings, roads, pois, opts=None):
    """POIs + roads -> [unit], each a ground-floor shop bay to build.

    unit = {"bld", "edge", "a", "b", "nrm", "t0", "t1", "family", "kind",
            "name", "tier"}  (t0/t1 are metres along the edge)
    """
    o = {"unit_w": UNIT_W, "fallback": True}
    if opts:
        o.update(opts)
    edges = facade_edges(buildings)
    facing = street_facing(edges, roads)
    if not facing:
        return []

    # ---- tier 1: attach each POI to its nearest street-facing facade
    idx = sorted(facing)
    mids = [((edges[i][2][0] + edges[i][3][0]) / 2.0,
             (edges[i][2][1] + edges[i][3][1]) / 2.0) for i in idx]
    g = _grid(mids)
    on_edge = {}
    for p in pois:
        px, py = p["pos"]
        best, bestd, bestt = None, POI_MAX_D, 0.0
        for k in _near(g, px, py):
            ei = idx[k]
            _bi, _e, a, c, L, _n = edges[ei]
            d, t = _seg_dist_t((px, py), a, c)
            if d < bestd:
                best, bestd, bestt = ei, d, t * L
        if best is not None:
            on_edge.setdefault(best, []).append((bestt, p))

    # ---- tier 3 support: where is there NO poi data at all?
    poi_pts = [p["pos"] for p in pois]
    poi_g = _grid(poi_pts) if poi_pts else {}
    blind_rings = max(1, int(FALLBACK_BLIND_R // _CELL))

    units = []
    for ei in idx:
        _bi, _e, a, c, L, nrm = edges[ei]
        here = sorted(on_edge.get(ei, []), key=lambda tp: tp[0])
        if here:
            tier = "densify" if len(here) >= DENSIFY_POIS else "poi"
            if tier == "densify":
                units.extend(_fill(edges[ei], o["unit_w"], here, "densify"))
            else:
                units.extend(_at_points(edges[ei], o["unit_w"], here))
            continue
        if not o["fallback"] or facing[ei] not in ("pedestrian", "living_street"):
            continue
        mx, my = (a[0] + c[0]) / 2.0, (a[1] + c[1]) / 2.0
        blind = True
        for k in _near(poi_g, mx, my, rings=blind_rings):
            if math.hypot(poi_pts[k][0] - mx, poi_pts[k][1] - my) <= FALLBACK_BLIND_R:
                blind = False
                break
        if blind:
            units.extend(_fill(edges[ei], o["unit_w"], [], "fallback",
                               every=FALLBACK_EVERY))
    return units


def _seg_dist_t(p, a, b):
    vx, vy = b[0] - a[0], b[1] - a[1]
    L2 = vx * vx + vy * vy
    if L2 <= 1e-12:
        return math.hypot(p[0] - a[0], p[1] - a[1]), 0.0
    t = max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / L2))
    return math.hypot(p[0] - (a[0] + vx * t), p[1] - (a[1] + vy * t)), t


def _unit(edge, t0, t1, poi, tier):
    bi, ei, a, b, _L, nrm = edge
    return {"bld": bi, "edge": ei, "a": a, "b": b, "nrm": nrm,
            "t0": t0, "t1": t1, "tier": tier,
            "family": (poi or {}).get("family", "retail"),
            "kind": (poi or {}).get("kind"), "name": (poi or {}).get("name")}


def _fill(edge, unit_w, here, tier, every=1):
    """Divide the whole facade into equal bays; assign POIs to the bay they
    fall in so each bay keeps a plausible family/name."""
    L = edge[4]
    if L < UNIT_W_MIN:
        return []
    # Round UP so a long facade never becomes one absurdly wide bay (a 12 m
    # frontage is two shops, not one 12 m shop), then back off if that would
    # make the bays narrower than a real shop unit.
    n = max(1, int(math.ceil(L / unit_w)))
    while n > 1 and L / n < UNIT_W_MIN:
        n -= 1
    w = L / n
    out = []
    for k in range(n):
        if k % every:
            continue
        t0, t1 = k * w, (k + 1) * w
        poi = None
        for t, p in here:
            if t0 <= t < t1:
                poi = p
                break
        if poi is None and here:
            poi = min(here, key=lambda tp: abs(tp[0] - (t0 + t1) / 2.0))[1]
        out.append(_unit(edge, t0, t1, poi, tier))
    return out


def _at_points(edge, unit_w, here):
    """One bay centred on each POI, clipped to the facade and never overlapping."""
    L = edge[4]
    out, cursor = [], 0.0
    for t, p in here:
        w = min(unit_w, L)
        t0 = max(cursor, min(t - w / 2.0, L - w))
        t1 = t0 + w
        if t1 - t0 < UNIT_W_MIN or t0 < cursor - 1e-9:
            continue
        out.append(_unit(edge, t0, t1, p, "poi"))
        cursor = t1
    return out


# ============================================================================
# Geometry
# ============================================================================

def _quad(md, p0, p1, p2, p3, mat):
    b = len(md["verts"])
    md["verts"].extend([p0, p1, p2, p3])
    md["faces"].append([b, b + 1, b + 2, b + 3])
    md["mats"].append(mat)
    if md.get("uvs") is not None:
        md["uvs"].append(None)


def _box(md, cx, cy, z0, z1, t, nrm, w, depth, mat, out0=0.0):
    """Axis-aligned-in-local-frame box centred at (cx,cy) on the wall plane,
    spanning w along the wall tangent t and depth along the outward normal."""
    hx, hy = t[0] * w / 2.0, t[1] * w / 2.0
    corners = []
    for d in (out0, out0 + depth):
        for sx in (-1.0, 1.0):
            corners.append((cx + hx * sx + nrm[0] * d, cy + hy * sx + nrm[1] * d))
    (i0, i1, o0, o1) = corners
    ring = [i0, i1, o1, o0]
    geom.add_prism(md, ring, z0, z1, mat, mat, mat)


def _wall_box(md, cx, cy, z0, z1, t, nrm, w, front, mat):
    """A box attached to the facade, spanning -WALL_EMBED..`front` outward.

    `front` is the ABSOLUTE projection from the wall plane, so a caller reads as
    "this reaches the cavity mouth" instead of doing the arithmetic — and no
    caller can reintroduce a rear face at 0.0, which is the facade itself.
    """
    _box(md, cx, cy, z0, z1, t, nrm, w, front + WALL_EMBED, mat,
         out0=-WALL_EMBED)


def build_units(units, buildings, base_z_of, opts=None):
    """[unit] -> MeshData: glazed bay, pilasters, signboard fascia, recess
    reveals, warm interior, plus attached awning / blade sign / wall panel.

    base_z_of(bld_index) -> ground z for that building (terrain sample), so a
    shopfront sits on the same base the walls do.
    """
    o = {"awnings": True, "blades": True, "panels": True, "neon": True}
    if opts:
        o.update(opts)
    md = geom.new_meshdata()
    md["uvs"] = []
    for u_i, u in enumerate(units):
        tr = trade_of(u)
        mat_fascia, mat_frame = tr["fascia"], tr["frame"]
        mat_riser, mat_goods = tr["riser"], tr["goods"]
        bi = u["bld"]
        b = buildings[bi] if 0 <= bi < len(buildings) else {}
        bh = float(b.get("height") or 9.0)
        gh = min(GROUND_H_MAX, max(2.6, bh * GROUND_H_FRAC))
        z0 = float(base_z_of(bi))
        a, nrm = u["a"], u["nrm"]
        bx, by = u["b"]
        L = math.hypot(bx - a[0], by - a[1])
        if L < 1e-6:
            continue
        t = ((bx - a[0]) / L, (by - a[1]) / L)
        w = u["t1"] - u["t0"]
        if w < UNIT_W_MIN:
            continue
        # unit centre on the wall plane
        tc = (u["t0"] + u["t1"]) / 2.0
        cx, cy = a[0] + t[0] * tc, a[1] + t[1] * tc

        glass_h = min(GLASS_H_MAX, gh - FASCIA_H - SILL_H - 0.15)
        if glass_h < 1.1:
            continue
        z_sill = z0 + SILL_H
        z_head = z_sill + glass_h
        z_fascia1 = z_head + FASCIA_H
        inner_w = max(1.0, w - PIER_W)

        # --- pilasters at both unit edges. They must project PAST the cavity
        # mouth or they end up buried inside it and the units stop reading as
        # separate shops.
        # A pilaster stops BELOW the fascia band, buried in the lintel, never at
        # fascia height. Running it to z_fascia1 looked fine on one unit and
        # broke at every boundary between two: `gh` is derived from the host
        # building's own height, so neighbouring units on different buildings
        # have different fascia tops, and the taller unit's light plaster pier
        # stuck up through its shorter neighbour's dark signboard as a white
        # stub. Ending it under the band makes that geometrically impossible,
        # and a continuous fascia over separated bays is what a real terrace of
        # shopfronts looks like anyway. 2x STACK_LAP, not 1x: the fascia's own
        # underside is one lap below z_head1, and matching it would put the two
        # faces on a shared plane.
        z_pier1 = z_head + HEAD_H - 2.0 * STACK_LAP
        for s in (-1.0, 1.0):
            px = cx + t[0] * s * (w / 2.0 - PIER_W / 2.0)
            py = cy + t[1] * s * (w / 2.0 - PIER_W / 2.0)
            _wall_box(md, px, py, z0 - GROUND_SINK, z_pier1,
                      t, nrm, PIER_W, CAVITY_D + PIER_PROJ, MAT_PIER)

        # --- recessed glazing + reveals + warm interior
        def wp(off, along, z):     # wall point: offset out, along tangent
            return (cx + t[0] * along + nrm[0] * off,
                    cy + t[1] * along + nrm[1] * off, z)

        hw = inner_w / 2.0
        # Decide the entrance door BEFORE the interior is built: the shelving has
        # to know where the doorway is, or it racks straight across it.
        has_door = bool(tr["door"]) and inner_w > DOOR_W + 1.2
        door_side = (1.0 if (u_i % 2) else -1.0) if has_door else 0.0
        door_c = door_side * (hw - DOOR_W / 2.0 - 0.10)
        if has_door and door_side > 0.0:
            sh_lo, sh_hi = -hw + 0.06, door_c - DOOR_W / 2.0 - 0.08
        elif has_door:
            sh_lo, sh_hi = door_c + DOOR_W / 2.0 + 0.08, hw - 0.06
        else:
            sh_lo, sh_hi = -hw + 0.06, hw - 0.06
        sh_w, sh_c = max(0.0, sh_hi - sh_lo), (sh_lo + sh_hi) / 2.0
        # --- the cavity: a box projecting CAVITY_D, so you look THROUGH the
        # glass into a lit interior. Faces point inward (toward the shopper) for
        # the returns, because the cavity is viewed from outside.
        back, front = BACK_OFF, CAVITY_D
        # lit back wall
        _quad(md, wp(back, -hw, z_sill), wp(back, hw, z_sill),
              wp(back, hw, z_head), wp(back, -hw, z_head), MAT_LIGHT)
        # Ceiling + floor of the cavity, held PLANE_SEP inside the frame planes:
        # flush against them the floor was coplanar with the stall riser's top
        # and the ceiling with the surround head's underside.
        z_ceil, z_floor = z_head - PLANE_SEP, z_sill + PLANE_SEP
        _quad(md, wp(back, -hw, z_ceil), wp(back, hw, z_ceil),
              wp(front, hw, z_ceil), wp(front, -hw, z_ceil), mat_frame)
        _quad(md, wp(front, -hw, z_floor), wp(front, hw, z_floor),
              wp(back, hw, z_floor), wp(back, -hw, z_floor), mat_frame)
        # side returns
        for s in (-1.0, 1.0):
            _quad(md, wp(back, s * hw, z_sill), wp(front, s * hw, z_sill),
                  wp(front, s * hw, z_head), wp(back, s * hw, z_head), mat_frame)
        # Shelves of goods. Timber, not the frame colour: against a warm interior
        # the shelves have to CONTRAST or they vanish into the glow and the
        # cavity reads as an empty lightbox. The COUNT is the trade's: a
        # bookshop racks four, a boutique hangs none, and that difference is
        # legible through the glass from across the street.
        n_shelf = int(tr["shelves"]) if sh_w > 0.4 else 0
        for k in range(n_shelf):
            f = (k + 1.0) / (n_shelf + 1.0)
            zs = z_sill + (z_head - z_sill) * f
            shx = cx + t[0] * sh_c + nrm[0] * (back + 0.10)
            shy = cy + t[1] * sh_c + nrm[1] * (back + 0.10)
            _box(md, shx, shy, zs, zs + SHELF_T, t, nrm, sh_w, 0.26, MAT_WOOD)
            # ...and the goods ON the shelf, in the trade's own colour. Sits a
            # hair above the shelf top so the two are not coplanar.
            if mat_goods and sh_w > 0.6:
                _box(md, cx + t[0] * sh_c + nrm[0] * (back + 0.11),
                     cy + t[1] * sh_c + nrm[1] * (back + 0.11),
                     zs + SHELF_T + PLANE_SEP,
                     zs + SHELF_T + PLANE_SEP + GOODS_H,
                     t, nrm, sh_w - 0.18, 0.20, mat_goods)
        # --- glazing at the FRONT of the cavity (transparent, see matlib)
        _quad(md, wp(front, -hw, z_sill), wp(front, hw, z_sill),
              wp(front, hw, z_head), wp(front, -hw, z_head), MAT_GLASS)
        # Glazing bars. Without them one big empty pane reads as a flat panel
        # however good the interior is — the mullion/transom grid is what says
        # "shop window" at a glance, and it costs a handful of faces.
        # Bars run STACK_LAP past the sill and head so their ends are buried in
        # the riser below and the surround above; flush, their end caps were
        # coplanar with the riser's top and the head's underside.
        # A jeweller fits a security grille: the same bars at GRILLE_EVERY
        # spacing instead of MULLION_EVERY, which reads as protected glazing.
        spacing = GRILLE_EVERY if tr["grille"] else MULLION_EVERY
        n_mull = max(0, int(inner_w / spacing) - 1)
        for k in range(n_mull):
            mx_ = -hw + inner_w * (k + 1.0) / (n_mull + 1.0)
            _box(md, cx + t[0] * mx_, cy + t[1] * mx_,
                 z_sill - STACK_LAP, z_head + STACK_LAP,
                 t, nrm, MULLION_W, 0.07, mat_frame, out0=front - 0.035)
        # The transom is planted PLANE_SEP proud of the mullions rather than
        # flush with them: in the same plane, the two bars' front faces are
        # coplanar and overlapping wherever they cross. Real joinery laps one
        # member over the other for the same reason it looks right.
        z_tr = z_head - max(0.34, (z_head - z_sill) * 0.22)
        _box(md, cx, cy, z_tr, z_tr + TRANSOM_H, t, nrm, inner_w,
             0.07, mat_frame, out0=front - 0.035 + PLANE_SEP)
        # --- surround: head + jambs framing the cavity mouth.
        # Each member gets its OWN projection, stepped by PLANE_SEP. FRAME_PROJ
        # and FASCIA_PROJ are both 0.10, so the head, the jambs and the fascia
        # all reached exactly CAVITY_D + 0.10 and their front faces were
        # coplanar everywhere they overlapped. The step is what a real shopfront
        # does anyway: the signboard stands proud of the lintel, the lintel
        # proud of its jambs.
        z_head1 = z_head + HEAD_H
        f_head = front + FRAME_PROJ - PLANE_SEP
        f_jamb = f_head - PLANE_SEP
        _wall_box(md, cx, cy, z_head, z_head1, t, nrm, inner_w + 0.12,
                  f_head, mat_frame)
        # Jambs run INTO the head above and the riser below rather than meeting
        # them face to face — a jamb sits exactly at the head's outer edge, so
        # abutting made both their top and bottom planes shared and overlapping.
        # They die HALFWAY up the head, not at its top face: the fascia already
        # starts one STACK_LAP below that, and two members retreating by the
        # same lap just meet on a new shared plane instead of the old one.
        for s in (-1.0, 1.0):
            jx = cx + t[0] * s * (hw + 0.06)
            jy = cy + t[1] * s * (hw + 0.06)
            _wall_box(md, jx, jy, z_sill - STACK_LAP, z_head + HEAD_H * 0.5,
                      t, nrm, 0.12, f_jamb, mat_frame)
        # --- stall riser: the solid base the cavity sits on, in the trade's own
        # material — glazed tile for a butcher, stone for a jeweller
        _wall_box(md, cx, cy, z0 - GROUND_SINK, z_sill, t, nrm, inner_w + 0.12,
                  front + 0.04, mat_riser)

        # --- entrance door: a real recessed opening beside the display window.
        # Pushed back to the cavity's BACK wall so it reads as a way in rather
        # than a panel stuck on the front, and set into the riser so there is no
        # step across the threshold. Takes the door_w off one end of the glazing,
        # which is why it is drawn over the riser: the riser spans the full bay
        # and the door simply interrupts it.
        if has_door:
            dxc = door_c
            dx_ = cx + t[0] * dxc
            dy_ = cy + t[1] * dxc
            z_door1 = z_head - DOOR_HEAD_DROP
            # Reveal: a shallow box of frame colour framing the opening. It
            # stands PLANE_SEP proud of the stall riser rather than flush — the
            # riser's own front face is at front + 0.04, and matching it put the
            # two on one plane across the whole doorway.
            _box(md, dx_, dy_, z0 - GROUND_SINK, z_door1 + 0.10,
                 t, nrm, DOOR_W + 0.16, 0.10, mat_frame,
                 out0=front + 0.04 + PLANE_SEP - 0.10)
            # the leaf itself, standing at the back of the reveal
            _box(md, dx_, dy_, z0, z_door1, t, nrm, DOOR_W, 0.05,
                 mat_frame, out0=DOOR_SET)
            # glazed upper panel, a hair proud of the leaf so they never share
            # a plane
            _quad(md,
                  wp(DOOR_SET + 0.05 + PLANE_SEP, dxc - DOOR_W * 0.34,
                     z0 + DOOR_PANEL_Z),
                  wp(DOOR_SET + 0.05 + PLANE_SEP, dxc + DOOR_W * 0.34,
                     z0 + DOOR_PANEL_Z),
                  wp(DOOR_SET + 0.05 + PLANE_SEP, dxc + DOOR_W * 0.34,
                     z_door1 - 0.18),
                  wp(DOOR_SET + 0.05 + PLANE_SEP, dxc - DOOR_W * 0.34,
                     z_door1 - 0.18), MAT_GLASS)

        # --- signboard fascia across the full unit, forward of the cavity mouth
        # so it reads as the sign board above the shop, not a band behind it.
        # Starts inside the surround head for the same reason as the jambs.
        _wall_box(md, cx, cy, z_head1 - STACK_LAP, z_fascia1, t, nrm, w,
                  CAVITY_D + FASCIA_PROJ, mat_fascia)

        # --- trade sign projecting off the fascia: the pharmacy's green cross is
        # the canonical one, and a cross reads as "pharmacy" from the end of the
        # street where no amount of lettering would. Two crossed plates on a
        # bracket, all above the fascia so it never collides with an awning.
        if tr["blade"]:
            zc = z_fascia1 + TRADE_BLADE_W * 0.75
            arm = CAVITY_D + TRADE_BLADE_ARM
            _wall_box(md, cx, cy, zc - 0.04, zc + 0.04, t, nrm, 0.06,
                      arm - PLANE_SEP, mat_frame)
            for long_axis in (True, False):
                lw = TRADE_BLADE_W if long_axis else TRADE_BLADE_W * 0.34
                lh = TRADE_BLADE_W * 0.34 if long_axis else TRADE_BLADE_W
                # the plate hangs perpendicular to the wall, so its width runs
                # along the outward normal and its thickness along the tangent
                _box(md, cx + nrm[0] * arm, cy + nrm[1] * arm,
                     zc - lh / 2.0, zc + lh / 2.0, nrm, t, lw, 0.05,
                     tr["blade"], out0=-0.025 - (PLANE_SEP if long_axis else 0.0))

        # --- attached extras, deterministic per unit so rebuilds match
        seed = (u["bld"] * 131 + u["edge"] * 17 + u_i) & 0xFFFFFF
        r = geom.hash01(seed)
        r2 = geom.hash01(seed ^ 0x5A5A5A)
        if o["awnings"] and u_i % AWNING_EVERY == 0 and u["family"] in ("food", "retail"):
            # Awnings start at the cavity mouth and reach over the pavement, and
            # each picks a different fabric from MAT_AWNINGS with its own depth
            # and drop, so a run of shops is not one repeated canopy.
            fabric = MAT_AWNINGS[int(r * len(MAT_AWNINGS)) % len(MAT_AWNINGS)]
            proj = CAVITY_D + AWNING_PROJ * (0.75 + 0.5 * r2)
            zt = z_head + 0.10
            zb = zt - AWNING_DROP * (0.8 + 0.4 * r)
            a0 = CAVITY_D
            _quad(md, wp(a0, -hw, zt), wp(a0, hw, zt),
                  wp(proj, hw, zb), wp(proj, -hw, zb), fabric)
            for s in (-1.0, 1.0):   # side gussets
                bq = len(md["verts"])
                md["verts"].extend([wp(a0, s * hw, zt), wp(proj, s * hw, zb),
                                    wp(a0, s * hw, zb)])
                md["faces"].append([bq, bq + 1, bq + 2])
                md["mats"].append(fabric)
                if md.get("uvs") is not None:
                    md["uvs"].append(None)
        # One projecting sign per bay: a trade that has its own (the pharmacy
        # cross) does not also get the generic blade board. Two signs on one
        # frontage collide as well as reading wrong.
        if o["blades"] and u_i % BLADE_EVERY == 1 and not tr["blade"]:
            zb = z0 + BLADE_Z + r * 0.25
            arm = CAVITY_D + BLADE_ARM
            # The arm stops just short of the board's outer edge, and sits one
            # STACK_LAP below its top, so both its end cap and its top cap die
            # INSIDE the board rather than flush with the board's own faces.
            _wall_box(md, cx, cy, zb + BLADE_H - 0.06 - STACK_LAP,
                      zb + BLADE_H - STACK_LAP,
                      t, nrm, 0.06, arm + BLADE_W - PLANE_SEP, MAT_FRAME)
            _box(md, cx + nrm[0] * (arm + BLADE_W / 2.0),
                 cy + nrm[1] * (arm + BLADE_W / 2.0),
                 zb, zb + BLADE_H, nrm, t, BLADE_W, BLADE_T, MAT_BOARD,
                 out0=-BLADE_T / 2.0)
        if o["panels"] and u_i % PANEL_EVERY == 2:
            # advertisement poster flat on the bare wall ABOVE the shopfront, so
            # it stays on the wall plane rather than out at the cavity mouth
            pz = z_fascia1 + 0.35
            off = (r - 0.5) * max(0.0, w - PANEL_W - 0.4)
            poster = MAT_POSTERS[int(r2 * len(MAT_POSTERS)) % len(MAT_POSTERS)]
            _wall_box(md, cx + t[0] * off, cy + t[1] * off, pz, pz + PANEL_H,
                      t, nrm, PANEL_W, PANEL_T, poster)
        if o["neon"] and u_i % NEON_EVERY == 3:
            # neon tube under the fascia: a single emissive bar reads as a lit
            # sign at any distance and costs 6 faces
            nz = z_head + 0.20
            # _box takes a DEPTH, not a front extent: passing the absolute
            # projection here made the tube 0.77 m deep, so it spanned 0.72 to
            # 1.49 m and hung a lit bar half a metre over the pavement.
            # ...and it starts INSIDE the signboard, not flush against its face.
            _box(md, cx, cy, nz, nz + NEON_H, t, nrm, w * 0.72,
                 NEON_PROJ + STACK_LAP, MAT_NEON,
                 out0=CAVITY_D + FASCIA_PROJ - STACK_LAP)
    return md


SIGN_MIN_W = 4.4            # fascias narrower than this get no lettering
SIGN_MAX_CHARS = 22
# Blender's default font covers Latin + Latin Extended-A, which is what Czech
# diacritics need (á í é ů ř č ž š ě). Anything above that — notably the ❤ that
# appears in a few OSM names — has no glyph and renders as a blank box, so it is
# dropped rather than shown.
SIGN_MAX_CODEPOINT = 0x24F


def sign_text(name):
    """OSM name -> a string safe to set as font-curve body, or '' to skip."""
    if not name:
        return ""
    kept = "".join(c for c in name.strip()
                   if c == " " or (ord(c) <= SIGN_MAX_CODEPOINT and c.isprintable()))
    kept = " ".join(kept.split())          # collapse whitespace
    if len(kept) < 2 or len(kept) > SIGN_MAX_CHARS:
        return ""
    return kept


def sign_anchor(unit, buildings, base_z):
    """Where a unit's lettering goes: (centre xyz, tangent, normal, cap height).

    Lives here so build.py never has to re-derive the fascia geometry — if the
    fascia moves, the text moves with it.
    """
    a, b, nrm = unit["a"], unit["b"], unit["nrm"]
    L = math.hypot(b[0] - a[0], b[1] - a[1])
    if L < 1e-6:
        return None
    t = ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
    w = unit["t1"] - unit["t0"]
    bi = unit["bld"]
    bh = float((buildings[bi] if 0 <= bi < len(buildings) else {}).get("height") or 9.0)
    gh = min(GROUND_H_MAX, max(2.6, bh * GROUND_H_FRAC))
    glass_h = min(GLASS_H_MAX, gh - FASCIA_H - SILL_H - 0.15)
    if glass_h < 1.1:
        return None
    z_head = base_z + SILL_H + glass_h
    z_lo, z_hi = z_head + 0.16, z_head + 0.16 + FASCIA_H
    out = CAVITY_D + FASCIA_PROJ + 0.012      # just off the signboard face
    tc = (unit["t0"] + unit["t1"]) / 2.0
    pos = (a[0] + t[0] * tc + nrm[0] * out,
           a[1] + t[1] * tc + nrm[1] * out,
           (z_lo + z_hi) / 2.0)
    return {"pos": pos, "t": t, "n": nrm, "cap": FASCIA_H * 0.52, "width": w}


# ============================================================================
# Pavement clutter
# ============================================================================

PROP_EVERY = 2              # 1 in N units gets clutter outside it
PROP_OUT_MIN = 0.55         # stand-off from the cavity mouth (m)
PROP_OUT_MAX = 1.30
MAT_WOOD = "wood"
MAT_LEAF = "leaves"
MAT_METAL = "metal_dark"


def _yaw(t, nrm, ang):
    """Rotate a unit's (tangent, outward normal) frame by ang radians, so a prop
    can sit at any angle instead of every crate lining up with the wall."""
    c, s = math.cos(ang), math.sin(ang)
    return ((t[0] * c - nrm[0] * s, t[1] * c - nrm[1] * s),
            (t[0] * s + nrm[0] * c, t[1] * s + nrm[1] * c))


def _a_board(md, x, y, z, t, nrm, r):
    """A-frame chalkboard: two leaning panels."""
    h, wd = 0.85 + 0.15 * r, 0.62
    for s in (-1.0, 1.0):
        lean = 0.17 * s
        b = len(md["verts"])
        md["verts"].extend([
            (x + t[0] * -wd / 2 + nrm[0] * lean, y + t[1] * -wd / 2 + nrm[1] * lean, z),
            (x + t[0] * wd / 2 + nrm[0] * lean, y + t[1] * wd / 2 + nrm[1] * lean, z),
            (x + t[0] * wd / 2, y + t[1] * wd / 2, z + h),
            (x + t[0] * -wd / 2, y + t[1] * -wd / 2, z + h)])
        md["faces"].append([b, b + 1, b + 2, b + 3])
        md["mats"].append(MAT_BOARD)
        if md.get("uvs") is not None:
            md["uvs"].append(None)


def _crate(md, x, y, z, t, nrm, r):
    sz = 0.40 + 0.18 * r
    _box(md, x, y, z, z + sz * 0.8, t, nrm, sz, sz, MAT_WOOD, out0=-sz / 2)


def _planter(md, x, y, z, t, nrm, r):
    sz = 0.42 + 0.14 * r
    _box(md, x, y, z, z + 0.42, t, nrm, sz, sz, MAT_PIER, out0=-sz / 2)
    _box(md, x, y, z + 0.42, z + 0.42 + 0.34 + 0.2 * r, t, nrm,
         sz * 0.85, sz * 0.85, MAT_LEAF, out0=-sz * 0.85 / 2)


def _cafe_table(md, x, y, z, t, nrm, r):
    _box(md, x, y, z, z + 0.72, t, nrm, 0.09, 0.09, MAT_METAL, out0=-0.045)
    _box(md, x, y, z + 0.72, z + 0.76, t, nrm, 0.68, 0.68, MAT_METAL, out0=-0.34)
    for s in (-1.0, 1.0):     # two chairs, offset to the sides
        ox, oy = t[0] * s * 0.62, t[1] * s * 0.62
        _box(md, x + ox, y + oy, z, z + 0.45, t, nrm, 0.40, 0.40,
             MAT_METAL, out0=-0.20)


_PROP_KINDS = (_a_board, _crate, _planter, _cafe_table)


def build_props(units, buildings, base_z_of, opts=None):
    """Pavement clutter outside the shops.

    Kind, position along the frontage, stand-off and YAW are all drawn from the
    unit's hash — the point is that no two shopfronts get the same arrangement,
    and nothing lines up parallel to the wall, which is what made the first
    prop pass look like a shelf display rather than a street.
    """
    o = {"every": PROP_EVERY}
    if opts:
        o.update(opts)
    md = geom.new_meshdata()
    md["uvs"] = []
    for u_i, u in enumerate(units):
        if u_i % o["every"]:
            continue
        a, nrm, bx_, by_ = u["a"], u["nrm"], u["b"][0], u["b"][1]
        L = math.hypot(bx_ - a[0], by_ - a[1])
        if L < 1e-6:
            continue
        t = ((bx_ - a[0]) / L, (by_ - a[1]) / L)
        z0 = float(base_z_of(u["bld"]))
        seed = (u["bld"] * 7919 + u["edge"] * 131 + u_i * 17) & 0xFFFFFF
        r1 = geom.hash01(seed)
        r2 = geom.hash01(seed ^ 0x3C3C3C)
        r3 = geom.hash01(seed ^ 0x7A1B2C)
        n_here = 1 + (1 if r3 > 0.62 else 0)
        for k in range(n_here):
            # Separate hashes per attribute: driving kind, angle AND size from
            # one value correlates them, so a street ends up with only the two
            # kinds that value happens to land on. Adding the running index
            # guarantees the whole library appears along a frontage even if the
            # hash is poorly spread over a handful of samples.
            r_kind = geom.hash01(seed ^ (0xA5A5 * (k + 1)))
            r_ang = geom.hash01(seed ^ (0x5A5A * (k + 1)))
            r_size = geom.hash01(seed ^ (0x33CC * (k + 1)))
            along = u["t0"] + (u["t1"] - u["t0"]) * (0.18 + 0.64 * ((r1 + 0.37 * k) % 1.0))
            out = CAVITY_D + PROP_OUT_MIN + (PROP_OUT_MAX - PROP_OUT_MIN) * ((r2 + 0.5 * k) % 1.0)
            px = a[0] + t[0] * along + nrm[0] * out
            py = a[1] + t[1] * along + nrm[1] * out
            ang = (r_ang - 0.5) * 2.2       # +/- 63 deg off wall-parallel
            pt, pn = _yaw(t, nrm, ang)
            kind = (int(r_kind * len(_PROP_KINDS)) + u_i + k) % len(_PROP_KINDS)
            _PROP_KINDS[kind](md, px, py, z0, pt, pn, r_size)
    return md


# ============================================================================
def plane_hygiene(md, label):
    """Assert no two VISIBLE faces of `md` share a plane and overlap.

    Lives at module scope so every mesh the module builds can be checked,
    not just the first fixture: doors, grilles and projecting trade signs
    are geometry combinations a four-bay fixture never exercises.
    """
    COINCIDENT = 0.002   # planes closer than this are coplanar in practice
    def _flat(axis):
        """Faces lying flat in a plane ⟂ axis, as (offset, polygon, material).

        Grouping by plane is not enough on its own: four units in a row
        legitimately put four stall-riser tops at the same z and never overlap,
        because they are at different x. Only faces that share a plane AND
        overlap within it contest the same pixels.
        """
        p, q = [i for i in (0, 1, 2) if i != axis]
        out = []
        for f, m in zip(md["faces"], md["mats"]):
            vals = [md["verts"][i][axis] for i in f]
            if max(vals) - min(vals) >= 1e-9:
                continue
            out.append((vals[0],
                        [(md["verts"][i][p], md["verts"][i][q]) for i in f], m))
        return out

    def _laps(p1, p2, tol=1e-4):
        """Do two convex polygons share AREA? Separating-axis test.

        Area, not bounding boxes: geom.add_prism tessellates every cap, so the
        two triangles of one quad have identical bboxes while tiling the plane
        without overlapping at all — a bbox test reports that as a z-fight.
        Edge-to-edge contact is not an overlap either, which is what tol buys.
        """
        for poly in (p1, p2):
            n = len(poly)
            for i in range(n):
                (ax, ay), (bx, by) = poly[i], poly[(i + 1) % n]
                nx, ny = -(by - ay), bx - ax
                ln = math.hypot(nx, ny)
                if ln < 1e-12:
                    continue
                nx, ny = nx / ln, ny / ln
                r1 = [nx * x + ny * y for x, y in p1]
                r2 = [nx * x + ny * y for x, y in p2]
                if min(r2) - max(r1) >= -tol or min(r1) - max(r2) >= -tol:
                    return False        # separating axis found -> disjoint
        return True

    def _fmt(poly):
        xs, ys = [p[0] for p in poly], [p[1] for p in poly]
        return (f"[{min(xs):.3f}..{max(xs):.3f} x "
                f"{min(ys):.3f}..{max(ys):.3f}]")

    # Fixture faces -Y, so the building's facade is the plane y == 0 and
    # "outside the wall", where geometry is actually visible, is y < 0. Faces
    # BEHIND the facade are exempt throughout: the module's whole premise is
    # that nothing cuts an opening in the wall, so anything recessed is hidden
    # by the wall and cannot contest a pixel however coplanar it is. That is
    # what makes WALL_EMBED a fix rather than a relocation of the problem.
    def _visible(off):
        return off < -COINCIDENT

    on_wall = [(off, m) for off, _p, m in _flat(1) if abs(off) < COINCIDENT]
    assert not on_wall, (
        f"{len(on_wall)} faces lie in the facade plane and will z-fight the "
        f"building wall: {sorted({m for _o, m in on_wall})}")
    n_checked = 0
    bad = []
    for axis, plane_kind in ((1, "wall-parallel"), (2, "horizontal")):
        # A horizontal face's polygon is in (x, y), so it reaches outside the
        # wall when any of its y ordinates does. It must also be at or above
        # grade: GROUND_SINK deliberately puts the pilaster and stall-riser
        # undersides below the pavement, where the terrain hides them for the
        # same reason the wall hides an embedded rear face. The fixture builds
        # on base_z_of == 0.0, so grade is z == 0 here.
        faces = [(o, p, m) for o, p, m in _flat(axis)
                 if (_visible(o) if axis == 1 else
                     (_visible(min(v[1] for v in p)) and o > -COINCIDENT))]
        n_checked += len(faces)
        for i, (o1, b1, m1) in enumerate(faces):
            for o2, b2, m2 in faces[i + 1:]:
                if abs(o1 - o2) > COINCIDENT or not _laps(b1, b2):
                    continue
                bad.append(f"    {plane_kind} plane {o1:+.4f}: "
                           f"{m1} {_fmt(b1)} vs {m2} {_fmt(b2)}")
    # Report EVERY offending pair, not just the first: these come in families
    # (one mis-set projection collides with several members), and fixing them
    # one traceback at a time hides how many there really are.
    assert not bad, (
        f"{len(bad)} coplanar-and-overlapping face pairs will z-fight.\n"
        + "\n".join(bad[:20])
        + ("\n    ..." if len(bad) > 20 else "")
        + "\nStacked solids must interpenetrate (STACK_LAP), not abut.")
    print(f"plane hygiene [{label}] ok ({n_checked} flat faces checked pairwise, "
          f"none coplanar-overlapping, none in the facade plane)")


if __name__ == "__main__":
    def _dot_out(v, u):
        """How far a vertex sits along the unit's OUTWARD normal from its wall
        plane. Positive = proud of the facade, which is the only place geometry
        is visible (nothing cuts an opening in the wall)."""
        n, a = u["nrm"], u["a"]
        return (v[0] - a[0]) * n[0] + (v[1] - a[1]) * n[1]

    def check(md, label):
        assert md["faces"], label + ": empty"
        assert len(md["mats"]) == len(md["faces"]), label + ": mats"
        if md.get("uvs") is not None:
            assert len(md["uvs"]) == len(md["faces"]), label + ": uvs"
        nv = len(md["verts"])
        for f in md["faces"]:
            assert len(f) >= 3 and all(0 <= i < nv for i in f), label + ": idx"
        for v in md["verts"]:
            assert len(v) == 3 and all(math.isfinite(c) for c in v), label + ": NaN"

    # a 20x12 block on the north side of an east-west street at y=-10
    ring = [(0.0, 0.0), (20.0, 0.0), (20.0, 12.0), (0.0, 12.0)]
    assert geom.ring_area_signed(ring) > 0, "fixture must be CCW"
    blds = [{"ring": ring, "height": 15.0}]
    roads = [{"class": "residential", "pts": [(-20.0, -10.0), (40.0, -10.0)]}]

    # ---- outward normal must point AWAY from the footprint -------------------
    edges = facade_edges(blds)
    assert len(edges) == 4, len(edges)
    south = next(e for e in edges if abs(e[2][1]) < 1e-9 and abs(e[3][1]) < 1e-9)
    assert south[5][1] < -0.99, f"south facade normal must face -Y: {south[5]}"
    # a CW ring must give the same outward direction
    edges_cw = facade_edges([{"ring": list(reversed(ring)), "height": 15.0}])
    south_cw = next(e for e in edges_cw if abs(e[2][1]) < 1e-9 and abs(e[3][1]) < 1e-9)
    assert south_cw[5][1] < -0.99, f"CW winding flipped the normal: {south_cw[5]}"
    print("outward normals ok (CCW and CW rings agree)")

    # ---- only the street-facing facade qualifies -----------------------------
    facing = street_facing(edges, roads)
    assert len(facing) == 1, f"expected 1 street-facing facade, got {len(facing)}"
    assert edges[next(iter(facing))][5][1] < -0.99, "wrong facade faces the street"
    print("street-facing filter ok (courtyard/rear walls rejected)")

    # ---- tier 1: a single POI gives ONE unit, centred on it ------------------
    poi = {"pos": (5.0, -0.4), "family": "retail", "kind": "clothes", "name": "Moda"}
    u1 = plan(blds, roads, [poi])
    assert len(u1) == 1, u1
    assert u1[0]["tier"] == "poi" and u1[0]["kind"] == "clothes"
    assert abs((u1[0]["t0"] + u1[0]["t1"]) / 2.0 - 5.0) < 1e-6, u1[0]
    # ---- tier 2: two POIs on one facade fill the whole frontage --------------
    poi2 = {"pos": (14.0, -0.4), "family": "food", "kind": "cafe", "name": "Kav"}
    u2 = plan(blds, roads, [poi, poi2])
    assert all(x["tier"] == "densify" for x in u2), u2
    assert abs(u2[-1]["t1"] - 20.0) < 1e-9, "densify must cover the facade"
    # every bay must be a plausible shop width — never one giant bay
    for x in u2:
        wd = x["t1"] - x["t0"]
        assert UNIT_W_MIN <= wd <= UNIT_W + 1e-9, f"implausible bay width {wd}"
    # a facade just under 2x the target must split, not stay one wide bay
    long_ring = [(0.0, 0.0), (11.9, 0.0), (11.9, 12.0), (0.0, 12.0)]
    long_b = [{"ring": long_ring, "height": 15.0}]
    lr = [{"class": "residential", "pts": [(-20.0, -10.0), (40.0, -10.0)]}]
    lu = plan(long_b, lr, [{"pos": (3.0, -0.4), "family": "food", "kind": "cafe"},
                           {"pos": (9.0, -0.4), "family": "retail", "kind": "gift"}])
    assert len(lu) == 2, f"11.9 m frontage must be 2 bays, got {len(lu)}"
    assert all(x["t1"] - x["t0"] <= UNIT_W + 1e-9 for x in lu), lu
    fams = {x["family"] for x in u2}
    assert fams == {"retail", "food"}, fams   # each bay inherits a nearby POI
    print(f"placement ok (1 POI -> 1 unit; 2 POIs -> {len(u2)} units filling 20 m)")

    # ---- tier 3: fallback only on pedestrian streets, only when POI-blind ----
    ped = [{"class": "pedestrian", "pts": [(-20.0, -10.0), (40.0, -10.0)]}]
    assert plan(blds, ped, []) , "fallback should fire with no POIs at all"
    assert all(x["tier"] == "fallback" for x in plan(blds, ped, []))
    assert len(plan(blds, ped, [])) == 2, "fallback fills every 2nd bay of 3"
    assert plan(blds, roads, []) == [], "no fallback on an ordinary street"
    far = {"pos": (5.0, -0.4), "family": "food", "kind": "cafe"}
    assert all(x["tier"] != "fallback" for x in plan(blds, ped, [far])), \
        "fallback must not fire where POI data exists"
    assert plan(blds, ped, [], {"fallback": False}) == [], "fallback switchable"
    print("fallback ok (pedestrian-only, POI-blind-only, switchable)")

    # ---- geometry -----------------------------------------------------------
    md = build_units(u2, blds, lambda bi: 0.0)
    check(md, "shopfronts")
    mats = set(md["mats"])
    assert MAT_GLASS in mats and MAT_LIGHT in mats, sorted(mats)
    # One display pane per unit, plus one upper panel for each unit whose trade
    # fits an entrance door. Kept exact rather than relaxed to ">= len(u2)":
    # the point of the original assertion was that no SECOND hidden lit plane
    # gets emitted per bay, and a loose bound would stop catching that.
    n_doors = sum(1 for x in u2
                  if trade_of(x)["door"]
                  and max(1.0, (x["t1"] - x["t0"]) - PIER_W) > DOOR_W + 1.2)
    assert md["mats"].count(MAT_GLASS) == len(u2) + n_doors, \
        f'{md["mats"].count(MAT_GLASS)} panes for {len(u2)} units + {n_doors} doors'
    assert mats & set(MAT_AWNINGS), "no awning emitted"
    assert MAT_LIGHT in mats, "cavity has no lit back wall"
    # the cavity must have real depth: glass at the front, lit wall at the back
    glass_d = [_dot_out(md["verts"][i], u2[0]) for f, m in zip(md["faces"], md["mats"])
               if m == MAT_GLASS for i in f]
    light_d = [_dot_out(md["verts"][i], u2[0]) for f, m in zip(md["faces"], md["mats"])
               if m == MAT_LIGHT for i in f]
    # The FRONT-most pane is the display glazing at the cavity mouth. An
    # entrance door also emits MAT_GLASS, set back at DOOR_SET, so taking the
    # nearest pane here measured the door's reveal and reported a 0.16 m cavity.
    depth = max(glass_d) - max(light_d)
    assert depth > 0.3, f"cavity is only {depth:.2f} m deep — no shop interior"
    zs = [v[2] for v in md["verts"]]
    # GROUND_SINK is deliberate: a box bottom exactly at grade is coplanar with
    # the pavement it stands on. Anything deeper than that is a bug.
    assert min(zs) >= -GROUND_SINK - 1e-9, \
        f"shopfront dips below the pavement: {min(zs)}"
    # nothing may poke through the building it is attached to
    assert max(zs) <= 15.0, f"shopfront exceeds building height: {max(zs)}"
    # the shop bay itself stays in the ground storey; only the attached signage
    # (blade sign, wall advertisement) rides higher up the facade
    shop_z = [md["verts"][i][2] for f, m in zip(md["faces"], md["mats"])
              if m == MAT_GLASS for i in f]
    assert max(shop_z) <= min(GROUND_H_MAX, 15.0 * GROUND_H_FRAC) + 1e-9, max(shop_z)
    sign_z = [md["verts"][i][2] for f, m in zip(md["faces"], md["mats"])
              if m == MAT_BOARD for i in f]
    assert max(sign_z) > max(shop_z), "no signage above the shopfront glazing"
    # EVERY part must stand proud of the wall plane, glazing included. Nothing
    # cuts an opening in the building wall, so anything at or behind the plane
    # is invisible in the render even though the geometry exists — the bug the
    # first three renders had (fascias and awnings visible, glazing missing).
    # Fixture faces -Y, so "outside the wall" means y < 0.
    for mat_name in (MAT_GLASS, MAT_BOARD, MAT_FRAME, MAT_PIER):
        ys = [md["verts"][i][1] for f, m in zip(md["faces"], md["mats"])
              if m == mat_name for i in f]
        assert ys, f"no {mat_name} geometry"
        assert min(ys) < -1e-9, \
            f"{mat_name} does not project past the wall (min y={min(ys):.3f}) " \
            f"— it will be hidden inside the facade"
    glass_y = [md["verts"][i][1] for f, m in zip(md["faces"], md["mats"])
               if m == MAT_GLASS for i in f]
    assert abs(min(glass_y) + CAVITY_D) < 1e-9, \
        f"glazing should sit {CAVITY_D} m proud at the cavity mouth: {min(glass_y)}"

    plane_hygiene(md, "shopfronts")

    # ---- trade variety: ten legible shop types ------------------------------
    # v2 varied only the awning fabric and the sign text, so a whole street read
    # as the same cafe repeated. This asserts the recipes actually reach the
    # mesh — and it runs the plane check over them too, because doors, grilles
    # and projecting crosses are new geometry combinations that can collide in
    # ways the four-unit fixture never exercises.
    kinds = ("bakery", "butcher", "books", "chemist", "greengrocer", "cafe",
             "jewelry", "pub", "clothes", "convenience")
    vring = [(0.0, 0.0), (140.0, 0.0), (140.0, 14.0), (0.0, 14.0)]
    vb = [{"ring": vring, "height": 17.0}]
    vroads = [{"class": "residential", "pts": [(-20.0, -10.0), (170.0, -10.0)]}]
    vpois = [{"pos": (8.0 + 13.0 * i, -0.5), "family": "retail", "kind": k,
              "name": k.title()} for i, k in enumerate(kinds)]
    vu = plan(vb, vroads, vpois)
    assert len(vu) >= 10, f"expected a long run of bays, got {len(vu)}"
    # Recipe coverage is tested on the MAPPING, not on the planner's POI-to-bay
    # assignment: which POI a given bay inherits is a placement heuristic with
    # its own tests, and letting it gate this assertion made a recipe bug and a
    # placement quirk indistinguishable.
    mapped = {trade_of({"kind": k, "family": "retail"})["trade"] for k in kinds}
    assert len(mapped) == 10, f"{len(mapped)} recipes for 10 kinds: {sorted(mapped)}"
    assert mapped == set(TRADES), sorted(mapped ^ set(TRADES))
    # ...then drive the GEOMETRY through every recipe by assigning one kind per
    # bay, so all ten are exercised in the mesh whatever the planner chose.
    for i, x in enumerate(vu):
        x["kind"] = kinds[i % len(kinds)]
    trades = {trade_of(x)["trade"] for x in vu}
    assert len(trades) >= 10, f"only {len(trades)} distinct trades: {sorted(trades)}"
    vm = build_units(vu, vb, lambda bi: 0.0)
    check(vm, "variety")
    vmats = set(vm["mats"])
    fascias = {m for m in vmats if m.startswith("fascia_")}
    risers = {m for m in vmats if m.startswith("riser_")}
    goods = {m for m in vmats if m.startswith("goods_")}
    assert len(fascias) >= 8, f"fascia colours barely vary: {sorted(fascias)}"
    assert len(risers) >= 3, f"stall risers barely vary: {sorted(risers)}"
    assert len(goods) >= 4, f"interiors barely vary: {sorted(goods)}"
    assert "pharma_cross" in vmats, "pharmacy emitted no cross sign"
    plane_hygiene(vm, "variety")
    print(f"variety ok ({len(trades)} trades over {len(vu)} bays, "
          f"{len(fascias)} fascia colours, {len(risers)} risers, "
          f"{len(goods)} goods, cross sign present)")

    print(f"geometry ok ({len(md['faces'])} faces for {len(u2)} units, "
          f"{len(md['faces']) // len(u2)}/unit)")

    # determinism
    m2 = build_units(u2, blds, lambda bi: 0.0)
    assert m2["verts"] == md["verts"], "build must be deterministic"

    # ---- pavement clutter: varied kind, position AND angle -------------------
    # a long frontage, because 4 units cannot show whether the LIBRARY varies
    long_ring2 = [(0.0, 0.0), (72.0, 0.0), (72.0, 12.0), (0.0, 12.0)]
    blds2 = [{"ring": long_ring2, "height": 16.0}]
    roads2 = [{"class": "residential", "pts": [(-20.0, -10.0), (95.0, -10.0)]}]
    u3 = plan(blds2, roads2, [{"pos": (10.0, -0.4), "family": "retail", "kind": "gift"},
                              {"pos": (55.0, -0.4), "family": "food", "kind": "cafe"}])
    assert len(u3) >= 10, f"expected a long run of units, got {len(u3)}"
    pm = build_props(u3, blds2, lambda bi: 0.0)
    check(pm, "props")
    pmats = set(pm["mats"])
    assert len(pmats) >= 3, f"prop library not varying: {sorted(pmats)}"
    pz = [v[2] for v in pm["verts"]]
    assert min(pz) >= -1e-9 and max(pz) < 2.0, f"props z {min(pz)}..{max(pz)}"
    # every prop must stand OUTSIDE the cavity mouth, on the pavement
    outs = [_dot_out(v, u3[0]) for v in pm["verts"]]
    assert min(outs) > CAVITY_D - 0.5, \
        f"clutter is inside the shop cavity (min out {min(outs):.2f})"
    # and they must NOT all share one yaw — that was the "shelf display" look
    edges_xy = set()
    for f in pm["faces"]:
        p0, p1 = pm["verts"][f[0]], pm["verts"][f[1]]
        d = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        if d > 1e-6:
            edges_xy.add(round(math.atan2(p1[1] - p0[1], p1[0] - p0[0]), 2))
    assert len(edges_xy) > 4, f"props share too few orientations: {edges_xy}"
    assert build_props(u3, blds2, lambda bi: 0.0)["verts"] == pm["verts"], \
        "props must be deterministic"
    print(f"props ok ({len(pm['faces'])} faces, {len(edges_xy)} distinct angles, "
          f"materials {sorted(pmats)})")

    # ---- shop-name lettering: sanitising and anchor placement ---------------
    assert sign_text("Česká spořitelna") == "Česká spořitelna", "diacritics dropped"
    assert sign_text("Bageterie ❤ Praha") == "Bageterie  Praha".replace("  ", " "), \
        sign_text("Bageterie ❤ Praha")
    assert sign_text("") == "" and sign_text(None) == ""
    assert sign_text("X") == "", "one-character names are not worth lettering"
    assert sign_text("a" * 40) == "", "over-long names must be skipped, not squeezed"
    assert all(ord(c) <= SIGN_MAX_CODEPOINT or c == " "
               for c in sign_text("Café ❤ Müller ✓")), "unrenderable glyph kept"
    an = sign_anchor(u3[0], blds2, 0.0)
    assert an is not None
    assert _dot_out((an["pos"][0], an["pos"][1]), u3[0]) > CAVITY_D, \
        "lettering must sit proud of the signboard face"
    assert an["pos"][2] > 2.0, f"lettering too low on the facade: {an['pos'][2]}"
    assert 0.2 < an["cap"] < FASCIA_H, an["cap"]
    print(f"sign text ok (cap {an['cap']:.2f} m at z={an['pos'][2]:.2f}, "
          f"emoji stripped, diacritics kept)")
    print("ALL shopfronts self-tests passed")
