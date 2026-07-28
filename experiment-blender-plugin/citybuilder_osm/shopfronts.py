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
BACK_OFF = 0.03             # lit back wall sits just off the wall plane
FRAME_PROJ = 0.10           # jamb/head surround projects past the glass
SHELF_N = 2                 # shelves of goods inside the cavity
SHELF_T = 0.07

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
        if b.get("part"):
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
        for s in (-1.0, 1.0):
            px = cx + t[0] * s * (w / 2.0 - PIER_W / 2.0)
            py = cy + t[1] * s * (w / 2.0 - PIER_W / 2.0)
            _box(md, px, py, z0, z_fascia1, t, nrm, PIER_W,
                 CAVITY_D + PIER_PROJ, MAT_PIER)

        # --- recessed glazing + reveals + warm interior
        def wp(off, along, z):     # wall point: offset out, along tangent
            return (cx + t[0] * along + nrm[0] * off,
                    cy + t[1] * along + nrm[1] * off, z)

        hw = inner_w / 2.0
        # --- the cavity: a box projecting CAVITY_D, so you look THROUGH the
        # glass into a lit interior. Faces point inward (toward the shopper) for
        # the returns, because the cavity is viewed from outside.
        back, front = BACK_OFF, CAVITY_D
        # lit back wall
        _quad(md, wp(back, -hw, z_sill), wp(back, hw, z_sill),
              wp(back, hw, z_head), wp(back, -hw, z_head), MAT_LIGHT)
        # ceiling + floor of the cavity
        _quad(md, wp(back, -hw, z_head), wp(back, hw, z_head),
              wp(front, hw, z_head), wp(front, -hw, z_head), MAT_FRAME)
        _quad(md, wp(front, -hw, z_sill), wp(front, hw, z_sill),
              wp(back, hw, z_sill), wp(back, -hw, z_sill), MAT_FRAME)
        # side returns
        for s in (-1.0, 1.0):
            _quad(md, wp(back, s * hw, z_sill), wp(front, s * hw, z_sill),
                  wp(front, s * hw, z_head), wp(back, s * hw, z_head), MAT_FRAME)
        # Shelves of goods. Timber, not the frame colour: against a warm interior
        # the shelves have to CONTRAST or they vanish into the glow and the
        # cavity reads as an empty lightbox.
        for k in range(SHELF_N):
            f = (k + 1.0) / (SHELF_N + 1.0)
            zs = z_sill + (z_head - z_sill) * f
            _box(md, cx + nrm[0] * (back + 0.10), cy + nrm[1] * (back + 0.10),
                 zs, zs + SHELF_T, t, nrm, inner_w - 0.12, 0.26, MAT_WOOD)
        # --- glazing at the FRONT of the cavity (transparent, see matlib)
        _quad(md, wp(front, -hw, z_sill), wp(front, hw, z_sill),
              wp(front, hw, z_head), wp(front, -hw, z_head), MAT_GLASS)
        # Glazing bars. Without them one big empty pane reads as a flat panel
        # however good the interior is — the mullion/transom grid is what says
        # "shop window" at a glance, and it costs a handful of faces.
        n_mull = max(0, int(inner_w / MULLION_EVERY) - 1)
        for k in range(n_mull):
            mx_ = -hw + inner_w * (k + 1.0) / (n_mull + 1.0)
            _box(md, cx + t[0] * mx_, cy + t[1] * mx_, z_sill, z_head,
                 t, nrm, MULLION_W, 0.07, MAT_FRAME, out0=front - 0.035)
        z_tr = z_head - max(0.34, (z_head - z_sill) * 0.22)
        _box(md, cx, cy, z_tr, z_tr + TRANSOM_H, t, nrm, inner_w,
             0.07, MAT_FRAME, out0=front - 0.035)
        # --- surround: head + jambs framing the cavity mouth
        _box(md, cx, cy, z_head, z_head + 0.16, t, nrm, inner_w + 0.12,
             front + FRAME_PROJ, MAT_FRAME)
        for s in (-1.0, 1.0):
            jx = cx + t[0] * s * (hw + 0.06)
            jy = cy + t[1] * s * (hw + 0.06)
            _box(md, jx, jy, z_sill, z_head + 0.16, t, nrm, 0.12,
                 front + FRAME_PROJ, MAT_FRAME)
        # --- stall riser: the solid base the cavity sits on
        _box(md, cx, cy, z0, z_sill, t, nrm, inner_w + 0.12,
             front + 0.04, MAT_PIER)

        # --- signboard fascia across the full unit, forward of the cavity mouth
        # so it reads as the sign board above the shop, not a band behind it
        _box(md, cx, cy, z_head + 0.16, z_fascia1, t, nrm, w,
             CAVITY_D + FASCIA_PROJ, MAT_BOARD)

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
        if o["blades"] and u_i % BLADE_EVERY == 1:
            zb = z0 + BLADE_Z + r * 0.25
            arm = CAVITY_D + BLADE_ARM
            _box(md, cx, cy, zb + BLADE_H - 0.06, zb + BLADE_H,
                 t, nrm, 0.06, arm + BLADE_W, MAT_FRAME)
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
            _box(md, cx + t[0] * off, cy + t[1] * off, pz, pz + PANEL_H,
                 t, nrm, PANEL_W, PANEL_H * 0.0 + PANEL_T, poster)
        if o["neon"] and u_i % NEON_EVERY == 3:
            # neon tube under the fascia: a single emissive bar reads as a lit
            # sign at any distance and costs 6 faces
            nz = z_head + 0.20
            _box(md, cx, cy, nz, nz + NEON_H, t, nrm, w * 0.72,
                 CAVITY_D + FASCIA_PROJ + 0.05, MAT_NEON,
                 out0=CAVITY_D + FASCIA_PROJ)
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
    assert {MAT_GLASS, MAT_BOARD, MAT_FRAME, MAT_PIER} <= mats, sorted(mats)
    # exactly one pane per unit — a second, hidden lit plane is wasted geometry
    assert md["mats"].count(MAT_GLASS) == len(u2), md["mats"].count(MAT_GLASS)
    assert mats & set(MAT_AWNINGS), "no awning emitted"
    assert MAT_LIGHT in mats, "cavity has no lit back wall"
    # the cavity must have real depth: glass at the front, lit wall at the back
    glass_d = [_dot_out(md["verts"][i], u2[0]) for f, m in zip(md["faces"], md["mats"])
               if m == MAT_GLASS for i in f]
    light_d = [_dot_out(md["verts"][i], u2[0]) for f, m in zip(md["faces"], md["mats"])
               if m == MAT_LIGHT for i in f]
    depth = min(glass_d) - max(light_d)
    assert depth > 0.3, f"cavity is only {depth:.2f} m deep — no shop interior"
    zs = [v[2] for v in md["verts"]]
    assert min(zs) >= -1e-9, f"shopfront dips below the pavement: {min(zs)}"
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
