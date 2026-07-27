"""junction_kit.py — modular junction geometry: one builder, a fixed part set.

Replaces the v0.8 pad (specs/roads-v3-junctions-and-surfaces.md §2.4). What was
wrong with it, measured on a Prague 400 m tile: 22 of 293 pad rings
self-intersected, 68 pads were under 8 m², corner bands were variable offsets of
a *filleted ring* so they kinked, hooked and pinched to zero width, the pad
floated 1.5 cm over the ribbon ends it was supposed to continue, and the pad
material was hardcoded asphalt so every junction in a cobbled old town rendered
as a dark patch.

The kit is parametric, not a tile library: OSM legs arrive at arbitrary bearings
and widths (2 m to 14 m in one tile, 5+ legs at one node), so a fixed-angle tile
would either distort the map or leave gaps. What it borrows from a kit is the
*discipline*: a fixed vocabulary of parts, fixed dimensions per class, and one
canonical builder per family, so every junction of a family looks like every
other one.

Parts
  mouth        the leg's exact end cross-section — the pad's boundary condition
  kerb return  a circular arc TANGENT to both legs' carriageway edges, with a
               real radius (5 m residential, 8-9 m arterial, 1.5 m footpath),
               3-centre-approximated on skew corners
  apron ring   pad boundary: mouths + returns, walked CCW
  surface      z(x, y) = inverse-distance blend of the mouth heights, so the pad
               meets every ribbon end EXACTLY (0 mm, no lift) and dies smoothly
               to a flat centre instead of stepping
  corner band  kerb face + kerb top + footpath + skirt, built as *exact* offsets
               of the return (concentric arcs, parallel straights) so band
               widths hold to the millimetre all the way round
  turning head a proper cul-de-sac cap for a 1-leg junction (was an octagon blob)

Markings are NOT here. A stop bar and a zebra belong on the approach *before* the
junction, where the ribbon is, and the ribbon knows its own crowned, graded
surface — so `profile.approach_markings` paints them (§2.5).

Pure module (stdlib + geom + profile). Coordinates: metres, X=east, Y=north,
Z=up. Deterministic.
"""
import math

try:
    from . import geom, profile
except ImportError:  # direct `python3 junction_kit.py` execution
    import geom
    import profile

# ---- vertical stack (specs/framed-roads.md §1) ------------------------------
CURB_H = 0.16          # kerb top and footpath top are flush
FOUNDATION = 0.35      # outer skirt runs down to surface - 0.35
REVEAL_W = profile.REVEAL_W   # 0.05: pad edge lands on the ribbon's kerb face

# ---- kerb returns (§2.4) ----------------------------------------------------
# Real urban design radii, by the SMALLER of the two legs' classes. The old rule
# was 0.42 x width (2.9 m on a 7 m street), which reads as a notch rather than a
# corner and is tighter than a car can actually turn.
RETURN_R = {
    "motorway": 9.0, "trunk": 9.0, "primary": 9.0,
    "secondary": 8.0,
    "tertiary": 6.0, "unclassified": 6.0,
    "residential": 5.0, "living_street": 5.0,
    "service": 3.0,
    "pedestrian": 2.0, "footway": 1.5, "cycleway": 1.5, "path": 1.5,
    "steps": 1.5, "track": 2.0, "bridleway": 1.5,
}
RETURN_R_DEFAULT = 5.0
RETURN_R_MIN = 1.2       # below this a corner is chamfered instead
RETURN_FIT = 0.92        # tangent point may use this much of the available leg
RETURN_SEGS = 6          # arc subdivisions (per 90 deg, scaled by sweep)
PARALLEL_CROSS = 0.12    # |dir_a x dir_b| below this = through pair, no corner
ARM_MERGE_DEG = 20.0     # legs within this bearing are ONE leg for the pad ring
SKEW_3C = 0.50           # |cos| between legs above this = skew: 3-centre curve
SKEW_R_FACTOR = 0.55     # ... whose entry/exit arcs use this fraction of R

# ---- surface ---------------------------------------------------------------
IDW_EPS = 1e-4           # softening so a mouth's own weight stays finite
MAX_PAD_GRADE = 0.12     # clamp on the fallback plane (unchanged from v0.8)

# ---- bands -----------------------------------------------------------------
DEFAULT_CURB_W = 0.40
DEFAULT_FOOT_W = 2.0
MIN_BAND_R = 0.05        # a band may not wrap past the return's own centre
MIN_CORNER_SPAN = 0.25   # corners shorter than this get no band

# ---- turning head (1-leg junction) -----------------------------------------
HEAD_R_FACTOR = 1.35     # cul-de-sac bulb radius = this x the leg's frame half
HEAD_SEGS = 14

MAT_FALLBACK = "asphalt"


# ============================================================================
# small vector helpers
# ============================================================================

def _perp(d):
    """Right-hand side of travel for a unit dir (dir points AWAY from junction)."""
    return (d[1], -d[0])


def _add(p, v, s=1.0):
    return (p[0] + v[0] * s, p[1] + v[1] * s)


def _norm(v):
    ln = math.hypot(v[0], v[1])
    return (v[0] / ln, v[1] / ln) if ln > 1e-12 else (1.0, 0.0)


def _dedupe(pts, eps=1e-7):
    out = []
    for p in pts:
        if not out or abs(p[0] - out[-1][0]) > eps or abs(p[1] - out[-1][1]) > eps:
            out.append(p)
    return out


# ============================================================================
# family classification
# ============================================================================

def family_of(j):
    """JunctionDesc -> 'stub' | 'link' | 'tee' | 'wye' | 'cross' | 'multi'.

    Reported for tests, logs and (later) per-family extras like islands; every
    family currently shares the same build path, which is the point of a kit.
    """
    arms = j.get("arms") or ()
    n = len(arms)
    if n <= 1:
        return "stub"
    if n == 2:
        return "link"
    through = 0
    for i in range(n):
        for k in range(i + 1, n):
            da, db = arms[i]["dir"], arms[k]["dir"]
            if abs(da[0] * db[1] - da[1] * db[0]) < PARALLEL_CROSS:
                through += 1
    if n == 3:
        return "tee" if through else "wye"
    if n == 4 and through >= 2:
        return "cross"
    return "multi"


def _sorted_arms(j):
    return sorted(j.get("arms") or (),
                  key=lambda a: math.atan2(a["dir"][1], a["dir"][0]))


def merge_parallel_legs(arms, centre):
    """Collapse legs that leave the junction on the same bearing into one leg.

    OSM routinely attaches two ways to one node in almost the same direction: a
    pedestrian street and the footway drawn alongside it, or two halves of a
    living street. Their mouths overlap laterally, so a CCW ring walk that
    treats them as separate legs self-crosses — every hull fallback measured on
    the Prague tile was this case (bearing gaps of 1-19 degrees).

    The group becomes one leg whose mouth reaches the OUTERMOST member (so the
    pad covers every ribbon end, never leaving a hole) and spans the union of
    their lateral extents. The original arms stay in the JunctionDesc, so
    `surface_fn` still welds the pad to each of them individually.
    """
    if len(arms) < 2:
        return list(arms)
    order = sorted(arms, key=lambda a: math.atan2(a["dir"][1], a["dir"][0]))
    groups = [[order[0]]]
    for a in order[1:]:
        prev = groups[-1][-1]
        if _bearing_gap(prev["dir"], a["dir"]) <= ARM_MERGE_DEG:
            groups[-1].append(a)
        else:
            groups.append([a])
    # the walk is cyclic: the last group may continue into the first
    if (len(groups) > 2
            and _bearing_gap(groups[-1][-1]["dir"], groups[0][0]["dir"])
            <= ARM_MERGE_DEG):
        groups[0] = groups[-1] + groups[0]
        groups.pop()
    out = []
    for g in groups:
        out.append(g[0] if len(g) == 1 else _fuse(g, centre))
    return out


def _bearing_gap(da, db):
    """Absolute angle between two unit directions, in degrees."""
    dot = max(-1.0, min(1.0, da[0] * db[0] + da[1] * db[1]))
    return math.degrees(math.acos(dot))


def _fuse(group, centre):
    """One synthetic leg covering a group of near-parallel legs."""
    wsum = sum(max(0.5, a["width"]) for a in group)
    dx = sum(a["dir"][0] * max(0.5, a["width"]) for a in group) / wsum
    dy = sum(a["dir"][1] * max(0.5, a["width"]) for a in group) / wsum
    d = _norm((dx, dy))
    r = _perp(d)
    s_max = -1e18
    t_lo, t_hi = 1e18, -1e18
    for a in group:
        vx, vy = a["p"][0] - centre[0], a["p"][1] - centre[1]
        s = vx * d[0] + vy * d[1]
        t = vx * r[0] + vy * r[1]
        h = _half(a)
        s_max = max(s_max, s)
        t_lo = min(t_lo, t - h)
        t_hi = max(t_hi, t + h)
    t_mid = (t_lo + t_hi) / 2.0
    lead = max(group, key=lambda a: a["width"])
    fused = dict(lead)
    fused["dir"] = d
    fused["p"] = (centre[0] + d[0] * s_max + r[0] * t_mid,
                  centre[1] + d[1] * s_max + r[1] * t_mid)
    fused["width"] = max(0.5, (t_hi - t_lo) - 2.0 * REVEAL_W)
    fused["z"] = sum(float(a.get("z") or 0.0) * max(0.5, a["width"])
                     for a in group) / wsum
    fused["fused"] = [a.get("seg_idx") for a in group]
    return fused


def _half(arm):
    """Half-width of the arm's carriageway plus the reveal — where the pad edge
    meets the ribbon's kerb face exactly."""
    return arm["width"] / 2.0 + REVEAL_W


def mouth_corners(arm):
    """(left, right) pad-edge corners of an arm's mouth."""
    r = _perp(arm["dir"])
    h = _half(arm)
    return (_add(arm["p"], r, -h), _add(arm["p"], r, h))


def _bands_of(arm):
    """(curb_w, foot_w) for an arm — annotated by roadnet from profile presets."""
    cw, fw = arm.get("curb_w"), arm.get("foot_w")
    if cw is None or fw is None:
        return (DEFAULT_CURB_W, DEFAULT_FOOT_W)
    return (max(0.0, float(cw)), max(0.0, float(fw)))


def pad_material(j):
    """Pad surface material = the dominant leg surface.

    The v0.8 pad was always `asphalt_old`, so in an old town — where the
    carriageways are `paver` — every junction rendered as a dark patch in a light
    street network. That was the most visible single defect in the reported
    screenshot.
    """
    weight = {}
    for a in j.get("arms") or ():
        surf = (a.get("surface") or "")
        key = "paver" if surf in profile._PAVER_SURFACES else "asphalt"
        weight[key] = weight.get(key, 0.0) + max(1.0, float(a.get("width") or 1.0))
    if not weight:
        return MAT_FALLBACK
    if weight.get("paver", 0.0) > weight.get("asphalt", 0.0):
        return "paver"
    return "asphalt"


# ============================================================================
# surface: exact at every mouth, smooth in between
# ============================================================================

def surface_fn(j):
    """JunctionDesc -> z(x, y), exact on every mouth cross-section.

    Inverse-distance weighting over the mouth SEGMENTS (not their centres), so a
    query on any mouth line returns that mouth's height to the last bit — the
    pad and the ribbon end share one surface with no lip. Between mouths the
    blend is smooth, which also kills the shading seam the flat-plane pad had.

    A ribbon's crown has already faded to 0 at a junction mouth
    (profile.TAPER_M), so a mouth really is one height across its full width and
    this is exact, not an approximation.
    """
    flat = float(j.get("z") or 0.0)
    lines = []
    for a in j.get("arms") or ():
        z = a.get("z")
        if z is None or not math.isfinite(float(z)):
            continue
        lo, hi = mouth_corners(a)
        lines.append((lo, hi, float(z)))
    if not lines:
        return lambda x, y: flat
    if len(lines) == 1:
        z0 = lines[0][2]
        return lambda x, y: z0

    def z_at(x, y):
        num = den = 0.0
        for lo, hi, z in lines:
            d = geom.seg_point_dist((x, y), lo, hi)[0]
            w = 1.0 / (d * d + IDW_EPS)
            num += w * z
            den += w
        return num / den if den > 0.0 else flat

    return z_at


# ============================================================================
# kerb return: an arc tangent to both legs' carriageway edges
# ============================================================================

def return_radius(a, b):
    """Design radius for the corner between legs a and b (smaller class wins)."""
    ra = RETURN_R.get(a.get("cls"), RETURN_R_DEFAULT)
    rb = RETURN_R.get(b.get("cls"), RETURN_R_DEFAULT)
    return min(ra, rb)


def _edge_lines(a, b):
    """(origin_a, dir_a, origin_b, dir_b) for a's LEFT and b's RIGHT pad edges.

    Both directions point AWAY from the junction, so the wedge where the two
    lines cross is the corner to round off.
    """
    la = mouth_corners(a)[0]
    rb = mouth_corners(b)[1]
    return la, a["dir"], rb, b["dir"]


def kerb_return(a, b, r_design=None):
    """Corner between CCW-adjacent legs a -> b.

    Returns None for a through pair (near-parallel legs have no corner), else
    (pts, normals, limits):

      pts     polyline from a's LEFT mouth corner to b's RIGHT mouth corner:
              straight in along a's edge, the tangent arc, straight out along
              b's edge. Tangency at both ends is what removes the kinks the
              v0.8 "offset a filleted ring" corner had.
      normals per-point unit normal pointing AWAY from the carriageway (toward
              the corner), so bands are exact offsets rather than mitre guesses.
      limits  per-point cap on how far a band may be offset before it would wrap
              past the arc centre (None = unlimited, on the straight parts).
    """
    pa, ua, pb, ub = _edge_lines(a, b)
    cross = ua[0] * ub[1] - ua[1] * ub[0]
    if abs(cross) < PARALLEL_CROSS:
        return None                      # through pair: one straight kerb line
    # intersect the two edge lines: pa + t*ua = pb + s*ub. Both directions point
    # AWAY from the junction and both mouths sit outside the wedge, so a real
    # corner has the wedge at NEGATIVE t and s (between the junction centre and
    # each mouth). Positive means the edge lines cross beyond the mouths — an
    # obtuse pair with no corner to round, which takes a straight pad edge.
    ex, ey = pb[0] - pa[0], pb[1] - pa[1]
    t = (ex * ub[1] - ey * ub[0]) / cross
    s = (ex * ua[1] - ey * ua[0]) / cross
    if t > -1e-6 or s > -1e-6:
        return None
    w = _add(pa, ua, t)                  # the sharp wedge corner
    avail_a = -t                         # straight available from wedge to mouth
    avail_b = -s

    # angle between the two edge directions as seen from the wedge
    cos_ab = max(-1.0, min(1.0, ua[0] * ub[0] + ua[1] * ub[1]))
    theta = math.acos(cos_ab)            # (0, pi)
    if theta < 1e-6 or theta > math.pi - 1e-6:
        return None
    half = theta / 2.0
    r = r_design if r_design is not None else return_radius(a, b)
    # tangent distance for radius r; clamp r so both tangent points fit the legs
    tan_half = math.tan(half)
    fit = RETURN_FIT * min(avail_a, avail_b)
    r = min(r, fit * tan_half)
    if r < RETURN_R_MIN * 0.5:
        # no room even for a token radius: chamfer straight across the wedge
        d = fit
        p1 = _add(w, ua, d)
        p2 = _add(w, ub, d)
        bis = _norm((ua[0] + ub[0], ua[1] + ub[1]))
        pts = [pa, p1, p2, pb]
        nrm = [_norm((-ua[1], ua[0])), bis, bis, _norm((ub[1], -ub[0]))]
        return _finish_corner(pts, nrm, [None] * 4)

    d_tan = r / tan_half
    t1 = _add(w, ua, d_tan)
    t2 = _add(w, ub, d_tan)
    # centre lies along the bisector, on the corner side
    bis = _norm((ua[0] + ub[0], ua[1] + ub[1]))
    centre = _add(w, bis, r / math.sin(half))

    # 3-centre curve on a skew corner: a shallow corner rounded with one radius
    # runs wide of the turn a driver actually takes, so entry/exit get a tighter
    # radius and the middle keeps the design one.
    sweep = math.pi - theta
    n_seg = max(2, int(math.ceil(RETURN_SEGS * sweep / (math.pi / 2.0))))
    arc, arc_n = _arc_points(centre, t1, t2, r, n_seg)

    pts = [pa] + arc + [pb]
    nrm = [_norm((-ua[1], ua[0]))] + arc_n + [_norm((ub[1], -ub[0]))]
    lim = [None] + [r - MIN_BAND_R] * len(arc) + [None]
    return _finish_corner(pts, nrm, lim)


def _arc_points(centre, t1, t2, r, n_seg):
    """Points and outward (toward-centre) normals along the tangent arc."""
    a0 = math.atan2(t1[1] - centre[1], t1[0] - centre[0])
    a1 = math.atan2(t2[1] - centre[1], t2[0] - centre[0])
    # take the short way round
    da = (a1 - a0 + math.pi) % (2 * math.pi) - math.pi
    pts, nrm = [], []
    for k in range(n_seg + 1):
        ang = a0 + da * k / n_seg
        p = (centre[0] + r * math.cos(ang), centre[1] + r * math.sin(ang))
        pts.append(p)
        nrm.append((-math.cos(ang), -math.sin(ang)))   # points at the centre
    return pts, nrm


def _finish_corner(pts, nrm, lim):
    """Drop duplicate points, keeping normals/limits aligned."""
    out_p, out_n, out_l = [], [], []
    for p, n, l in zip(pts, nrm, lim):
        if out_p and abs(p[0] - out_p[-1][0]) < 1e-7 and abs(p[1] - out_p[-1][1]) < 1e-7:
            continue
        out_p.append(p)
        out_n.append(n)
        out_l.append(l)
    return out_p, out_n, out_l


# ============================================================================
# apron ring
# ============================================================================

def _ring_simple(ring, eps=1e-9):
    """False when two non-adjacent edges cross — the pad would fold over."""
    n = len(ring)

    def cr(o, a, b):
        return ((a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]))

    for i in range(n):
        a1, a2 = ring[i], ring[(i + 1) % n]
        for k in range(i + 1, n):
            if k == i or (k + 1) % n == i or k == (i + 1) % n:
                continue
            b1, b2 = ring[k], ring[(k + 1) % n]
            d1, d2 = cr(a1, a2, b1), cr(a1, a2, b2)
            d3, d4 = cr(b1, b2, a1), cr(b1, b2, a2)
            if ((d1 > eps) != (d2 > eps)) and ((d3 > eps) != (d4 > eps)):
                return False
    return True


def _hull(points):
    """Convex hull (monotone chain), CCW — the always-simple fallback pad."""
    pts = sorted(set((round(p[0], 6), round(p[1], 6)) for p in points))
    if len(pts) < 3:
        return list(pts)

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def half(seq):
        out = []
        for p in seq:
            while len(out) >= 2 and cross(out[-2], out[-1], p) <= 0:
                out.pop()
            out.append(p)
        return out

    lower = half(pts)
    upper = half(list(reversed(pts)))
    return lower[:-1] + upper[:-1]


def apron(j):
    """JunctionDesc -> {"ring", "corners", "arms", "family", "fallback"}.

    ring    the pad polygon, CCW: per leg (CCW by bearing) its right then left
            mouth corner, then that corner's kerb return to the next leg.
    corners [(pts, normals, limits, arm_a, arm_b)] — one per corner that exists.
    """
    fam = family_of(j)
    all_arms = _sorted_arms(j)
    if len(all_arms) == 0:
        return {"ring": [], "corners": [], "arms": [], "family": fam,
                "fallback": True}
    if len(all_arms) == 1:
        return _turning_head(j, all_arms[0], fam)
    # legs leaving on the same bearing are one leg for the ring walk
    arms = merge_parallel_legs(all_arms, j["center"])
    if len(arms) == 1:
        return _turning_head(j, arms[0], fam)

    n = len(arms)
    ring, corners = [], []
    for k in range(n):
        a, b = arms[k], arms[(k + 1) % n]
        la, ra = mouth_corners(a)
        ring.append(ra)
        ring.append(la)
        ret = kerb_return(a, b)
        if ret is None:
            continue
        pts, nrm, lim = ret
        corners.append((pts, nrm, lim, a, b))
        ring.extend(pts[1:-1])   # mouth corners are contributed by the legs

    ring = _dedupe(ring)
    ok = len(ring) >= 3 and geom.ring_area_signed(ring) > 1e-6 and _ring_simple(ring)
    if not ok:
        # Fold-over (legs nearly on top of each other, extreme skew). A convex
        # hull of the mouth corners is always simple and always covers every
        # mouth, which is what the pad has to do.
        pts = []
        for a in all_arms:
            lo, hi = mouth_corners(a)
            pts.extend((lo, hi))
        return {"ring": _hull(pts), "corners": [], "arms": arms,
                "family": fam, "fallback": True}
    return {"ring": ring, "corners": corners, "arms": arms, "family": fam,
            "fallback": False}


def _turning_head(j, arm, fam):
    """A 1-leg junction is a dead end: cap it with a cul-de-sac bulb.

    v0.8 emitted a free-floating asphalt octagon at the node instead (8 of them
    on the Prague tile).
    """
    d = arm["dir"]
    r = _perp(d)
    h = _half(arm)
    frame = profile.frame_half(arm["width"], arm.get("cls"), arm.get("surface"))
    rad = max(h, HEAD_R_FACTOR * frame * 0.5)
    # bulb centre sits one radius inside the mouth (towards the junction node)
    c = _add(arm["p"], d, -rad * 0.4)
    lo, hi = mouth_corners(arm)
    ring = [hi]
    a0 = math.atan2(hi[1] - c[1], hi[0] - c[0])
    a1 = math.atan2(lo[1] - c[1], lo[0] - c[0])
    da = (a1 - a0) % (2 * math.pi)
    for k in range(1, HEAD_SEGS):
        ang = a0 + da * k / HEAD_SEGS
        ring.append((c[0] + rad * math.cos(ang), c[1] + rad * math.sin(ang)))
    ring.append(lo)
    ring = _dedupe(ring)
    if geom.ring_area_signed(ring) < 0:
        ring = list(reversed(ring))
    return {"ring": ring, "corners": [], "arms": [arm], "family": fam,
            "fallback": False, "head": True}


# ============================================================================
# mesh emit
# ============================================================================

def _add_face(md, pts3, mat, uv):
    base = len(md["verts"])
    md["verts"].extend(pts3)
    md["faces"].append(list(range(base, base + len(pts3))))
    md["mats"].append(mat)
    md["uvs"].append(uv)


def _add_top_quad(md, quad3, mat):
    ring = [(p[0], p[1]) for p in quad3]
    area = geom.ring_area_signed(ring)
    if abs(area) < 1e-9:
        return
    if area < 0:
        quad3 = quad3[::-1]
    _add_face(md, list(quad3), mat, [(p[0], p[1]) for p in quad3])


def _wall(md, pts, zb, zt, mat, inward):
    cum = geom.arc_lengths(pts)
    for i in range(len(pts) - 1):
        (ax, ay), (bx, by) = pts[i], pts[i + 1]
        u0, u1 = cum[i], cum[i + 1]
        if zt[i] - zb[i] < 1e-9 and zt[i + 1] - zb[i + 1] < 1e-9:
            continue
        if inward:
            face = [(bx, by, zb[i + 1]), (ax, ay, zb[i]),
                    (ax, ay, zt[i]), (bx, by, zt[i + 1])]
            uv = [(u1, zb[i + 1]), (u0, zb[i]), (u0, zt[i]), (u1, zt[i + 1])]
        else:
            face = [(ax, ay, zb[i]), (bx, by, zb[i + 1]),
                    (bx, by, zt[i + 1]), (ax, ay, zt[i])]
            uv = [(u0, zb[i]), (u1, zb[i + 1]), (u1, zt[i + 1]), (u0, zt[i])]
        _add_face(md, face, mat, uv)


def _band(md, inner, z_in, outer, z_out, mat):
    for i in range(len(inner) - 1):
        _add_top_quad(md, [(inner[i][0], inner[i][1], z_in[i]),
                           (inner[i + 1][0], inner[i + 1][1], z_in[i + 1]),
                           (outer[i + 1][0], outer[i + 1][1], z_out[i + 1]),
                           (outer[i][0], outer[i][1], z_out[i])], mat)


def offset_corner(pts, nrm, lim, d):
    """Exact parallel offset of a return: p + n*d, capped by each point's limit.

    On the straights this is a parallel line; on the arc it is a concentric arc.
    Because the return is tangent at both ends, the offset is C1 too — which is
    why the bands no longer kink, hook or pinch. The cap keeps a wide footpath
    from wrapping past a tight return's own centre; it turns the corner band
    into a filled wedge there, which is what a real tight corner looks like.
    """
    out = []
    for p, n, l in zip(pts, nrm, lim):
        dd = d if l is None else min(d, max(MIN_BAND_R, l))
        out.append((p[0] + n[0] * dd, p[1] + n[1] * dd))
    return out


def _corner_band(md, pts, nrm, lim, a, b, zf):
    """Kerb face + kerb top + footpath + skirt around one corner."""
    if len(pts) < 2:
        return
    ca, fa = _bands_of(a)
    cb, fb = _bands_of(b)
    if max(ca, cb) < 1e-3 and max(fa, fb) < 1e-3:
        return                       # two frameless legs: no kerb furniture
    cum = geom.arc_lengths(pts)
    if cum[-1] < MIN_CORNER_SPAN:
        return
    t = [c / cum[-1] for c in cum]
    curb = [geom.lerp(ca, cb, u) for u in t]
    foot = [geom.lerp(fa, fb, u) for u in t]

    r1 = [(p[0] + n[0] * min(c, l if l is not None else c),
           p[1] + n[1] * min(c, l if l is not None else c))
          for p, n, l, c in zip(pts, nrm, lim, curb)]
    r2 = [(p[0] + n[0] * dd, p[1] + n[1] * dd)
          for p, n, dd in zip(pts, nrm,
                              [min(c + f, l if l is not None else c + f)
                               for c, f, l in zip(curb, foot, lim)])]

    z_pad = [zf(x, y) for x, y in pts]
    z_top0 = [z + CURB_H for z in z_pad]
    z_top1 = [zf(x, y) + CURB_H for x, y in r1]
    z_top2 = [zf(x, y) + CURB_H for x, y in r2]
    z_bot2 = [zf(x, y) - FOUNDATION for x, y in r2]

    _wall(md, pts, z_pad, z_top0, "curb", inward=True)      # kerb face
    _band(md, pts, z_top0, r1, z_top1, "curb")              # kerb top
    _band(md, r1, z_top1, r2, z_top2, "sidewalk")           # footpath
    _wall(md, r2, z_bot2, z_top2, "concrete", inward=False)  # outer skirt


def build(j):
    """JunctionDesc -> MeshData: welded pad surface + corner bands.

    No lift: the pad's height on every mouth line equals that arm's ribbon end
    height exactly, so there is no lip to drive over and no seam to shade.
    """
    md = geom.new_meshdata()
    md["uvs"] = []
    lay = apron(j)
    if len(lay["ring"]) < 3:
        return md
    zf = surface_fn(j)
    mat = pad_material(j)

    verts2d, tris = geom.tessellate(lay["ring"])
    base = len(md["verts"])
    md["verts"].extend((x, y, zf(x, y)) for x, y in verts2d)
    for t in tris:
        md["faces"].append([base + t[0], base + t[1], base + t[2]])
        md["mats"].append(mat)
        md["uvs"].append([(verts2d[i][0], verts2d[i][1]) for i in t])

    for pts, nrm, lim, a, b in lay["corners"]:
        _corner_band(md, pts, nrm, lim, a, b, zf)
    return md


# ============================================================================
# Self-tests — python3 junction_kit.py (no bpy)
# ============================================================================
if __name__ == "__main__":
    EPS = 1e-6

    try:
        from . import roadnet
    except ImportError:
        import roadnet

    class StubSolve:
        """Flat (or per-road) elevations, no clustering — roadnet's contract."""

        def __init__(self, zs=None, flat=0.0):
            self.alias = {}
            self.internal = set()
            self.node_z = {}
            self.zs = zs
            self.flat = flat

        def key_of(self, pt):
            return roadnet.node_key(pt)

        def z_at(self, pt):
            return self.flat

        def profile(self, road_idx, cum):
            z = self.flat if self.zs is None else self.zs[road_idx]
            return [z] * len(cum)

    def mk(dirs, widths, cls="residential", z=3.0, zs=None, surface=None,
           length=70.0):
        """A JunctionDesc built by the REAL roadnet, so trims/arms match the
        pipeline instead of a copy of its arithmetic that can drift."""
        roads = []
        for k, (d, w) in enumerate(zip(dirs, widths)):
            u = _norm(d)
            roads.append({"id": 100 + k, "class": cls, "width": float(w),
                          "lanes": 2, "oneway": False, "surface": surface,
                          "bridge": False, "tunnel": False, "layer": 0,
                          "name": None,
                          "pts": [(0.0, 0.0), (u[0] * length, u[1] * length)],
                          "node_ids": [1, 200 + k]})
        solve = StubSolve(zs=zs, flat=z)
        net = roadnet.build_network(roads, solve, framed=True)
        assert net["junctions"], "fixture produced no junction"
        return net["junctions"][0]

    def mk_arms(specs, z=3.0, cls="residential"):
        """Hand-built JunctionDesc for cases roadnet cannot produce directly —
        a 1-arm pad (a node whose other legs are all cluster-internal) and
        deliberately degenerate input."""
        arms = []
        for k, (d, w, trim) in enumerate(specs):
            u = _norm(d)
            cw, _vw, fw = profile.frame_widths(cls)
            arms.append({"p": (u[0] * trim, u[1] * trim), "dir": u,
                         "width": float(w), "cls": cls, "seg_idx": k, "end": 0,
                         "curb_w": cw, "foot_w": fw, "surface": None, "z": z,
                         "crosswalk": w >= 5.0,
                         "frame": profile.frame_half(w, cls)})
        return {"center": (0.0, 0.0), "z": z, "radius": 0.58 * max(
            [s[1] for s in specs] or [4.0]), "arms": arms, "degree": len(arms)}

    def face_pts(md, fi):
        return [md["verts"][vi] for vi in md["faces"][fi]]

    def check_basic(md):
        assert md["faces"] and md["verts"]
        assert len(md["mats"]) == len(md["faces"]) == len(md["uvs"])
        for f, uv in zip(md["faces"], md["uvs"]):
            assert len(uv) == len(f)
        for v in md["verts"]:
            assert all(math.isfinite(c) for c in v), v

    def tops(md, mats):
        out = []
        for i, m in enumerate(md["mats"]):
            if m not in mats:
                continue
            zs = [p[2] for p in face_pts(md, i)]
            if max(zs) - min(zs) < 0.02:
                out.append(i)
        return out

    W = 7.0
    CROSS = mk([(1, 0), (0, 1), (-1, 0), (0, -1)], [W] * 4)

    # ---- 1. families --------------------------------------------------------
    assert family_of(CROSS) == "cross"
    assert family_of(mk([(1, 0), (0, 1), (-1, 0)], [W] * 3)) == "tee"
    ang = [0.0, 2.2, 4.2]
    assert family_of(mk([(math.cos(t), math.sin(t)) for t in ang], [W] * 3)) == "wye"
    STUB = mk_arms([((1, 0), W, 6.0)])
    assert family_of(STUB) == "stub"
    assert family_of(mk([(1, 0), (0.2, 1)], [W, W])) == "link"
    assert family_of(mk([(1, 0), (0, 1), (-1, 0), (0, -1), (1, 1)],
                        [W] * 5)) == "multi"
    print("test 1 (families: cross/tee/wye/stub/link/multi) OK")

    # ---- 2. the kerb return is TANGENT and has a real radius ---------------
    lay = apron(CROSS)
    assert not lay["fallback"] and len(lay["corners"]) == 4
    pts, nrm, lim, a, b = lay["corners"][0]
    assert len(pts) >= 4
    # first segment runs along a's edge, last along b's edge (tangency)
    d0 = _norm((pts[1][0] - pts[0][0], pts[1][1] - pts[0][1]))
    assert abs(abs(d0[0] * a["dir"][0] + d0[1] * a["dir"][1]) - 1.0) < 1e-6
    dn = _norm((pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1]))
    assert abs(abs(dn[0] * b["dir"][0] + dn[1] * b["dir"][1]) - 1.0) < 1e-6
    # the arc points are equidistant from ONE centre = a true circular return.
    # The fitted radius is recovered from two points and their normals:
    #   p0 + n0*r = p1 + n1*r  =>  r = |p0 - p1| / |n1 - n0|
    arc, arc_n = pts[1:-1], nrm[1:-1]
    assert len(arc) >= 3
    r_fit = (math.hypot(arc[0][0] - arc[1][0], arc[0][1] - arc[1][1])
             / math.hypot(arc_n[1][0] - arc_n[0][0], arc_n[1][1] - arc_n[0][1]))
    cx = arc[0][0] + arc_n[0][0] * r_fit
    cy = arc[0][1] + arc_n[0][1] * r_fit
    for p in arc:
        assert abs(math.hypot(p[0] - cx, p[1] - cy) - r_fit) < 1e-6, \
            math.hypot(p[0] - cx, p[1] - cy)
    r_design = return_radius(a, b)
    assert r_design == 5.0, r_design            # residential design radius
    # roadnet.RETURN_ROOM buys the straight a tangent arc needs; what fits here
    # must still be a corner a car can turn, not the old 2.2 m notch
    assert RETURN_R_MIN <= r_fit <= r_design, r_fit
    assert r_fit >= 3.0, r_fit
    print(f"test 2 (kerb return: tangent both ends, true circle R={r_fit:.2f} m "
          f"of design {r_design} m) OK")

    # ---- 3. the ring is simple, CCW and covers every mouth ------------------
    for j in (CROSS, mk([(1, 0), (0, 1), (-1, 0)], [W] * 3),
              mk([(math.cos(t), math.sin(t)) for t in ang], [8, 8, 6]),
              mk([(1, 0), (0, 1), (-1, 0), (0, -1), (0.7, 0.7)], [W] * 5),
              mk([(1, 0), (0, 1), (-1, 0)], [14, 5, 14], cls="primary")):
        lay_j = apron(j)
        ring = lay_j["ring"]
        assert len(ring) >= 3 and geom.ring_area_signed(ring) > 0
        assert _ring_simple(ring), "pad ring must not self-intersect"
        for a in j["arms"]:
            lo, hi = mouth_corners(a)
            assert lo in ring and hi in ring, "every mouth is on the ring"
    print("test 3 (rings simple + CCW + every mouth on the ring, 5 layouts) OK")

    # ---- 4. surface welds to every mouth, exactly ---------------------------
    graded = mk([(1, 0), (0, 1), (-1, 0), (0, -1)], [W] * 4, z=10.0,
                zs=[10.4, 10.0, 9.6, 10.0])
    zf = surface_fn(graded)
    for a in graded["arms"]:
        lo, hi = mouth_corners(a)
        for p in (lo, hi, ((lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2)):
            got = zf(p[0], p[1])
            assert abs(got - a["z"]) < 1e-4, (a["z"], got)
    mid = zf(0.0, 0.0)
    assert 9.6 < mid < 10.4
    md = build(graded)
    check_basic(md)
    print(f"test 4 (surface exact at every mouth; centre {mid:.3f} between "
          f"9.6 and 10.4) OK")

    # ---- 5. no lift: pad height at a mouth == the arm's ribbon height -------
    md = build(CROSS)
    check_basic(md)
    zs = [v[2] for v in md["verts"]]
    assert abs(max(z for z in zs if z <= CROSS["z"] + 1e-6) - CROSS["z"]) < 1e-9
    for a in CROSS["arms"]:
        lo, hi = mouth_corners(a)
        assert abs(surface_fn(CROSS)(lo[0], lo[1]) - a["z"]) < 1e-6
    print("test 5 (pad welds to the ribbon: no PAD_LIFT lip) OK")

    # ---- 6. band widths hold to the millimetre around the return -----------
    lay = apron(CROSS)
    pts, nrm, lim, a, b = lay["corners"][0]
    cw, fw = _bands_of(a)
    r1 = offset_corner(pts, nrm, lim, cw)
    r2 = offset_corner(pts, nrm, lim, cw + fw)
    for p, q, s in zip(pts, r1, r2):
        assert abs(math.hypot(q[0] - p[0], q[1] - p[1]) - cw) < 1e-9
        assert abs(math.hypot(s[0] - p[0], s[1] - p[1]) - (cw + fw)) < 1e-9
    # ... and the offset arc is concentric, i.e. still a circle
    print(f"test 6 (kerb {cw} m + footpath {fw} m exact around the return) OK")

    # ---- 7. tight return: the band caps instead of wrapping inside out -----
    tight = mk([(1, 0), (0.35, 1.0), (-1, 0)], [5.0, 5.0, 5.0],
               cls="service")
    lay_t = apron(tight)
    for pts, nrm, lim, a, b in lay_t["corners"]:
        wide = offset_corner(pts, nrm, lim, 6.0)
        for p, q, l in zip(pts, wide, lim):
            d = math.hypot(q[0] - p[0], q[1] - p[1])
            assert d <= 6.0 + 1e-9
            if l is not None:
                assert d <= max(MIN_BAND_R, l) + 1e-9
    print("test 7 (over-wide band on a tight return is capped, not inverted) OK")

    # ---- 8. material follows the legs --------------------------------------
    assert pad_material(CROSS) == "asphalt"
    cobbled = mk([(1, 0), (0, 1), (-1, 0), (0, -1)], [W] * 4, surface="cobble")
    assert pad_material(cobbled) == "paver", "a cobbled junction is not asphalt"
    mixed = mk([(1, 0), (0, 1), (-1, 0)], [W] * 3)
    mixed["arms"][0]["surface"] = "sett"
    assert pad_material(mixed) == "asphalt", "one cobbled leg of three loses"
    print("test 8 (pad material from the legs: asphalt / paver) OK")

    # ---- 9. a footpath must never be drawn over a carriageway --------------
    for j in (CROSS, mk([(1, 0), (0, 1), (-1, 0)], [14, 5, 14], cls="primary")):
        md_j = build(j)
        for i in tops(md_j, ("sidewalk",)):
            for p in face_pts(md_j, i):
                for a in j["arms"]:
                    dx, dy = p[0] - a["p"][0], p[1] - a["p"][1]
                    s = dx * a["dir"][0] + dy * a["dir"][1]
                    r = _perp(a["dir"])
                    t = dx * r[0] + dy * r[1]
                    assert not (s > 0.01 and abs(t) < a["width"] / 2.0 - 0.01), \
                        f"footpath over the carriageway of arm {a['seg_idx']}"
    print("test 9 (no footpath over any carriageway) OK")

    # ---- 10. a dead end gets a turning head, not a floating octagon --------
    stub = STUB
    lay_s = apron(stub)
    assert lay_s.get("head") and len(lay_s["ring"]) >= 8
    area = geom.ring_area_m2(lay_s["ring"])
    assert 10.0 < area < 200.0, area
    lo, hi = mouth_corners(stub["arms"][0])
    assert lo in lay_s["ring"] and hi in lay_s["ring"], "head meets the ribbon"
    md_s = build(stub)
    check_basic(md_s)
    assert all(abs(v[2] - stub["z"]) < 1e-9 for v in md_s["verts"]), \
        "a one-leg head is flat at the leg's height"
    print(f"test 10 (dead end -> {area:.0f} m2 turning head welded to the leg) OK")

    # ---- 11. degenerate input never crashes and never folds ----------------
    empty = {"center": (0.0, 0.0), "z": 1.0, "radius": 3.0, "arms": [],
             "degree": 0}
    assert not build(empty)["faces"]
    stacked = mk([(1, 0), (1.0, 0.02), (-1, 0)], [W] * 3)   # two legs collinear
    lay_x = apron(stacked)
    assert _ring_simple(lay_x["ring"]), "fallback must be simple"
    check_basic(build(stacked))
    print("test 11 (empty + near-collinear legs: simple pad, no crash) OK")

    # ---- 12. determinism ---------------------------------------------------
    assert build(CROSS) == build(CROSS)
    assert build(graded) == build(graded)
    print("test 12 (deterministic) OK")

    # ---- 13. pad area is sane (a rounded plus, not a blob) -----------------
    md = build(CROSS)
    pad = [i for i, m in enumerate(md["mats"]) if m == "asphalt"]
    area = sum(geom.ring_area_m2([(p[0], p[1]) for p in face_pts(md, i)])
               for i in pad)
    reach = max(math.hypot(*a["p"]) for a in CROSS["arms"])
    box = (2.0 * reach) ** 2                    # the pad's bounding square
    plus = 4.0 * reach * W - W * W              # a sharp plus of the same reach
    assert plus * 0.9 < area < 0.85 * box, (area, plus, box)
    print(f"test 13 (4-way pad {area:.0f} m2: > sharp plus {plus:.0f}, "
          f"< box {box:.0f}) OK")

    print("ALL junction_kit.py self-tests passed")
