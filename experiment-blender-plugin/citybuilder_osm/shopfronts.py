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
# The shopfront is APPLIED TO the facade, standing slightly proud of it — it is
# NOT recessed into it. Nothing cuts an opening in the building wall (walls come
# from roofs.build_building as solid faces), so a recessed pane is completely
# hidden behind the wall: the first renders showed pilasters, fascias and
# awnings but no glazing at all, because only outward-projecting parts survived.
PANE_PROJ = 0.03            # glazing stands this far out from the wall plane
FRAME_PROJ = 0.10           # surround (jambs/head/sill) projects a little more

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

MAT_GLASS = "shop_glass"
# (no separate interior material: the glazing pane carries its own warm
#  emission, because an opaque pane hides anything placed behind it)
MAT_BOARD = "signboard"
MAT_AWNING = "awning"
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
    o = {"awnings": True, "blades": True, "panels": True}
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

        # --- pilasters at both unit edges (projecting)
        for s in (-1.0, 1.0):
            px = cx + t[0] * s * (w / 2.0 - PIER_W / 2.0)
            py = cy + t[1] * s * (w / 2.0 - PIER_W / 2.0)
            _box(md, px, py, z0, z_fascia1, t, nrm, PIER_W, PIER_PROJ, MAT_PIER)

        # --- recessed glazing + reveals + warm interior
        def wp(off, along, z):     # wall point: offset out, along tangent
            return (cx + t[0] * along + nrm[0] * off,
                    cy + t[1] * along + nrm[1] * off, z)

        hw = inner_w / 2.0
        # Glazing: a SINGLE pane carrying the warm interior in its own emission
        # (see matlib._build_shop_glass), standing PROUD of the wall so the
        # facade cannot occlude it.
        _quad(md, wp(PANE_PROJ, -hw, z_sill), wp(PANE_PROJ, hw, z_sill),
              wp(PANE_PROJ, hw, z_head), wp(PANE_PROJ, -hw, z_head), MAT_GLASS)
        # surround: head, sill and two jambs as a shallow projecting frame, so
        # the shopfront still has relief without needing a hole in the wall
        fr_h = 0.16
        _box(md, cx, cy, z_head, z_head + fr_h, t, nrm, inner_w + 0.1,
             FRAME_PROJ, MAT_FRAME)
        _box(md, cx, cy, z_sill - fr_h, z_sill, t, nrm, inner_w + 0.1,
             FRAME_PROJ, MAT_FRAME)
        for s in (-1.0, 1.0):
            jx = cx + t[0] * s * (hw + 0.05)
            jy = cy + t[1] * s * (hw + 0.05)
            _box(md, jx, jy, z_sill, z_head, t, nrm, 0.10, FRAME_PROJ, MAT_FRAME)
        # stall riser below the glazing, down to the pavement
        _quad(md, wp(PANE_PROJ, -hw, z0), wp(PANE_PROJ, hw, z0),
              wp(PANE_PROJ, hw, z_sill), wp(PANE_PROJ, -hw, z_sill), MAT_FRAME)

        # --- signboard fascia across the full unit
        _box(md, cx, cy, z_head, z_fascia1, t, nrm, w, FASCIA_PROJ, MAT_BOARD)

        # --- attached extras, deterministic per unit so rebuilds match
        seed = (u["bld"] * 131 + u["edge"] * 17 + u_i) & 0xFFFFFF
        r = geom.hash01(seed)
        if o["awnings"] and u_i % AWNING_EVERY == 0 and u["family"] in ("food", "retail"):
            zt = z_head + 0.06
            zb = zt - AWNING_DROP
            _quad(md, wp(0.0, -hw, zt), wp(0.0, hw, zt),
                  wp(AWNING_PROJ, hw, zb), wp(AWNING_PROJ, -hw, zb), MAT_AWNING)
            for s in (-1.0, 1.0):   # side gussets
                bq = len(md["verts"])
                md["verts"].extend([wp(0.0, s * hw, zt), wp(AWNING_PROJ, s * hw, zb),
                                    wp(0.0, s * hw, zb)])
                md["faces"].append([bq, bq + 1, bq + 2])
                md["mats"].append(MAT_AWNING)
                if md.get("uvs") is not None:
                    md["uvs"].append(None)
        if o["blades"] and u_i % BLADE_EVERY == 1:
            zb = z0 + BLADE_Z + r * 0.25
            # bracket arm then the blade itself, hanging perpendicular to the wall
            _box(md, cx, cy, zb + BLADE_H - 0.06, zb + BLADE_H,
                 t, nrm, 0.06, BLADE_ARM + BLADE_W, MAT_FRAME)
            _box(md, cx + nrm[0] * (BLADE_ARM + BLADE_W / 2.0),
                 cy + nrm[1] * (BLADE_ARM + BLADE_W / 2.0),
                 zb, zb + BLADE_H, nrm, t, BLADE_W, BLADE_T, MAT_BOARD,
                 out0=-BLADE_T / 2.0)
        if o["panels"] and u_i % PANEL_EVERY == 2:
            pz = z_fascia1 + 0.35
            off = (r - 0.5) * max(0.0, w - PANEL_W - 0.4)
            _box(md, cx + t[0] * off, cy + t[1] * off, pz, pz + PANEL_H,
                 t, nrm, PANEL_W, PANEL_T, MAT_BOARD)
    return md


# ============================================================================
if __name__ == "__main__":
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
    assert MAT_AWNING in mats, "no awning emitted"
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
    assert abs(min(glass_y) + PANE_PROJ) < 1e-9, \
        f"glazing should sit {PANE_PROJ} m proud: {min(glass_y)}"
    print(f"geometry ok ({len(md['faces'])} faces for {len(u2)} units, "
          f"{len(md['faces']) // len(u2)}/unit)")

    # determinism
    m2 = build_units(u2, blds, lambda bi: 0.0)
    assert m2["verts"] == md["verts"], "build must be deterministic"
    print("ALL shopfronts self-tests passed")
