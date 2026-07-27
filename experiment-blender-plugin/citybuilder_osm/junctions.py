"""Junction meshes: asphalt pad, corner curb/footpath bands, crosswalks, stop lines.

v0.8 "junction kit". The pad ring is the osm2streets wedge walk (PLAN §3.2) and
every corner band is now a parallel OFFSET of that ring — a junction is literally
the road cross-section wrapped around the corner, so curb, footpath and skirt
meet the incoming ribbon edge-for-edge at the mouth. The previous version swept
each corner as a circular arc at ONE radius per junction, which neither touched
the arms' bands nor stayed off the asphalt; combined with arms whose footpaths
overlapped each other (roadnet only trimmed for the carriageway), a 4-way
crossing rendered as a cross of pavement laid over the road. roadnet.py now
trims on the full frame width, so the corners are empty when we get here and we
fill each one exactly once.

The pad is a least-squares PLANE through the arm mouth elevations rather than a
flat disc, so on a graded street the pad still meets every ribbon end instead of
stepping up to the node height.

Pure module — no bpy; consumes a roadnet JunctionDesc and returns MeshData.
Coordinates: metres, X=east, Y=north, Z=up (app spec is Y-up; already translated
here).
"""
import math

try:
    from . import geom, junction_kit
except ImportError:  # direct `python3 junctions.py` run
    import geom
    import junction_kit

# ---- vertical stack (specs/framed-roads.md §1) ----------------------------
PAD_LIFT = 0.015        # pad sits above trimmed road ends → no z-fight
MARK_LIFT = 0.07        # Y_CROSSWALK: crosswalks AND stop lines paint height
CURB_H = 0.16           # FRAME_CURB_H — curb top and footpath top are flush
FOUNDATION = 0.35       # outer skirt runs down to z − 0.35 (never floats)

# ---- pad ring ---------------------------------------------------------------
CORNER_CLEAR = 0.05     # mouth-corner lateral clearance (= profile REVEAL_W, so
                        # the pad edge lands exactly on the ribbon's curb face)
CORNER_R_MIN = 1.2      # curb radius floor at a corner (m)
CORNER_R_MAX = 6.0      # ... and ceiling
CORNER_R_FACTOR = 0.42  # target curb radius = 0.42 × narrower arm width
CORNER_SEGS = 5         # bezier subdivisions per filleted corner
FILLET_SEGS = 4         # round_polygon subdivisions (armless octagon fallback)
MAX_PAD_GRADE = 0.12    # pad plane gradient clamp (12 %)

# ---- corner bands ------------------------------------------------------------
DEFAULT_CURB_W = 0.40   # used when an arm carries no profile annotation
DEFAULT_FOOT_W = 2.0
MIN_CORNER_SPAN = 0.30  # corner spans shorter than this get no band

# ---- markings (specs/framed-roads.md §4) -----------------------------------
# Both live INSIDE the pad now (negative station = towards the junction centre).
# On the ribbon they would have floated over a crowned, graded surface; on the
# pad they share one plane with the asphalt they are painted on.
CROSSWALK_SPACING = 1.6  # lateral stripe pitch (0.8 stripe + 0.8 gap)
STRIPE_ALONG = 2.2      # stripe length along travel
STRIPE_WIDE = 0.8       # stripe width across travel
STOP_ZONE = 0.75        # metres inside the mouth reserved for the stop bar
STOP_IN = 0.38          # stop-bar centre, metres inside the mouth
STOP_THICK = 0.6
MIN_CROSSWALK_ALONG = 1.2   # below this the throat is too shallow to paint
STOP_MIN_DEPTH = 0.9
STOP_CLASSES = ("trunk", "primary", "secondary", "tertiary")


def _perp(d):
    """Right-hand side of travel for a unit dir (dir points AWAY from junction)."""
    return (d[1], -d[0])


def _dedupe_open(pts, eps=1e-6):
    """Drop consecutive duplicates from an OPEN polyline (never closes it)."""
    out = []
    for p in pts:
        if not out or abs(p[0] - out[-1][0]) > eps or abs(p[1] - out[-1][1]) > eps:
            out.append(p)
    return out


def round_polygon(ring, r, segs=FILLET_SEGS):
    """Fillet every vertex: pull back r along both edges, quadratic bezier arc.

    Pull-back is clamped to just under half of each adjacent edge so
    neighbouring fillets never overlap; degenerate corners pass through.
    Only the armless octagon fallback uses this now — real pads fillet their
    wedge corners individually (mouth corners must stay sharp so the ribbon
    butts against them).
    """
    n = len(ring)
    if n < 3 or r <= 1e-9:
        return list(ring)
    out = []
    for i in range(n):
        p_prev, v, p_next = ring[(i - 1) % n], ring[i], ring[(i + 1) % n]
        out.extend(_fillet_corner(p_prev, v, p_next, r, segs, pull=0.5))
    return geom.dedupe_ring(out)


def _fillet_corner(p_prev, v, p_next, r, segs=CORNER_SEGS, pull=0.45):
    """Quadratic-bezier round-off of vertex v → arc points (v itself if it
    degenerates). `pull` caps the pull-back as a fraction of each edge."""
    e0 = (p_prev[0] - v[0], p_prev[1] - v[1])
    e1 = (p_next[0] - v[0], p_next[1] - v[1])
    l0 = math.hypot(e0[0], e0[1])
    l1 = math.hypot(e1[0], e1[1])
    if l0 < 1e-9 or l1 < 1e-9:
        return [v]
    d = min(r, pull * l0, pull * l1)
    if d <= 1e-6:
        return [v]
    a = (v[0] + e0[0] / l0 * d, v[1] + e0[1] / l0 * d)
    b = (v[0] + e1[0] / l1 * d, v[1] + e1[1] / l1 * d)
    out = []
    for k in range(segs + 1):
        t = k / segs
        omt = 1.0 - t
        out.append((omt * omt * a[0] + 2 * omt * t * v[0] + t * t * b[0],
                    omt * omt * a[1] + 2 * omt * t * v[1] + t * t * b[1]))
    return out


def point_in_polygon(p, ring):
    """Even-odd ray cast; boundary points are not guaranteed either way."""
    x, y = p
    inside = False
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xin = x1 + (y - y1) / (y2 - y1) * (x2 - x1)
            if x < xin:
                inside = not inside
    return inside


# ---- pad elevation plane -------------------------------------------------------

def _solve3(m, rhs):
    """3×3 Gaussian elimination with partial pivoting; None when singular."""
    a = [list(m[i]) + [rhs[i]] for i in range(3)]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-9:
            return None
        a[col], a[piv] = a[piv], a[col]
        for r in range(3):
            if r == col:
                continue
            f = a[r][col] / a[col][col]
            for c in range(col, 4):
                a[r][c] -= f * a[col][c]
    return [a[i][3] / a[i][i] for i in range(3)]


def pad_plane(j):
    """JunctionDesc → z(x, y): the plane that best fits the arm mouth heights.

    A flat pad steps against every ribbon end on a graded street (the arms are
    trimmed metres back from the node, so their surface has already climbed).
    Fitting a plane keeps the seams tight; the gradient is clamped to
    MAX_PAD_GRADE so one bad elevation can't tilt a junction into the ground.
    Falls back to the flat JunctionDesc z when no arm carries an elevation.
    """
    cx, cy = j["center"]
    flat = float(j.get("z") or 0.0)
    pts = []
    for a in j.get("arms") or ():
        z = a.get("z")
        if z is None:
            continue
        z = float(z)
        if math.isfinite(z):
            pts.append((a["p"][0] - cx, a["p"][1] - cy, z))
    if not pts:
        return lambda x, y: flat

    gx = gy = 0.0
    if len(pts) >= 3:
        n = float(len(pts))
        sx = sum(p[0] for p in pts)
        sy = sum(p[1] for p in pts)
        sxx = sum(p[0] * p[0] for p in pts)
        syy = sum(p[1] * p[1] for p in pts)
        sxy = sum(p[0] * p[1] for p in pts)
        sz = sum(p[2] for p in pts)
        sxz = sum(p[0] * p[2] for p in pts)
        syz = sum(p[1] * p[2] for p in pts)
        sol = _solve3([[n, sx, sy], [sx, sxx, sxy], [sy, sxy, syy]],
                      [sz, sxz, syz])
        if sol:
            gx, gy = sol[1], sol[2]
    elif len(pts) == 2:
        (ax, ay, az), (bx, by, bz) = pts
        dx, dy = bx - ax, by - ay
        d2 = dx * dx + dy * dy
        if d2 > 1e-9:
            g = (bz - az) / d2
            gx, gy = g * dx, g * dy

    grade = math.hypot(gx, gy)
    if grade > MAX_PAD_GRADE:
        s = MAX_PAD_GRADE / grade
        gx, gy = gx * s, gy * s
    # re-centre so the pad always sits on the MEAN mouth height (exact for the
    # 1/2/3-arm cases, least-squares beyond)
    n = float(len(pts))
    z0 = (sum(p[2] for p in pts) / n
          - gx * sum(p[0] for p in pts) / n
          - gy * sum(p[1] for p in pts) / n)

    def z_at(x, y):
        return z0 + gx * (x - cx) + gy * (y - cy)

    return z_at


# ---- MeshData emit helpers (one face = its own verts; Blender merges later) --

def _add_face(md, pts3, mat, uv):
    base = len(md["verts"])
    md["verts"].extend(pts3)
    md["faces"].append(list(range(base, base + len(pts3))))
    md["mats"].append(mat)
    md["uvs"].append(uv)


def _add_top_quad(md, quad3, mat):
    """Near-horizontal quad of 3D points, planar world UVs (u,v = x,y metres),
    wound CCW seen from +Z. Degenerate (zero-area) quads are dropped."""
    ring = [(p[0], p[1]) for p in quad3]
    area = geom.ring_area_signed(ring)
    if abs(area) < 1e-9:
        return
    if area < 0:
        quad3 = quad3[::-1]
    _add_face(md, list(quad3), mat, [(p[0], p[1]) for p in quad3])


def _wall(md, pts, zb, zt, mat, inward):
    """Vertical wall along a polyline with per-point bottom/top heights.
    UV: u = metres along, v = z metres. inward=True faces the junction centre
    (spans run counter-clockwise around it, so that is the left normal)."""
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
    """Flat band between two parallel polylines (per-point heights)."""
    for i in range(len(inner) - 1):
        _add_top_quad(md, [(inner[i][0], inner[i][1], z_in[i]),
                           (inner[i + 1][0], inner[i + 1][1], z_in[i + 1]),
                           (outer[i + 1][0], outer[i + 1][1], z_out[i + 1]),
                           (outer[i][0], outer[i][1], z_out[i])], mat)


# ---- pad ring ------------------------------------------------------------------

def _mouth_corners(arm):
    """(left, right) carriageway mouth corners: p ∓ perp·(width/2 + 0.05).

    The +0.05 is profile.REVEAL_W, so the pad edge coincides exactly with the
    ribbon's curb face and the junction's curb wall continues the road's.
    """
    px, py = arm["p"]
    rx, ry = _perp(arm["dir"])
    h = arm["width"] / 2.0 + CORNER_CLEAR
    return ((px - rx * h, py - ry * h),   # left  (= −perp side)
            (px + rx * h, py + ry * h))   # right (= +perp side)


def _wedge_corner(a, b, center, max_reach):
    """osm2streets wedge corner between CCW-adjacent arms a → b: intersect a's
    LEFT edge line with b's RIGHT edge line (edges run along each arm's dir).
    None when the arms are near-parallel (through pair) or the intersection
    shoots past max_reach (shallow angles) — callers fall back to a straight
    edge / midpoint."""
    la = _mouth_corners(a)[0]
    rb = _mouth_corners(b)[1]
    da, db = a["dir"], b["dir"]
    cross = da[0] * db[1] - da[1] * db[0]
    if abs(cross) < 0.09:  # < ~5°: collinear through-pair → straight edge
        return None
    # solve la + t·da = rb + u·db
    ex, ey = rb[0] - la[0], rb[1] - la[1]
    t = (ex * db[1] - ey * db[0]) / cross
    wx, wy = la[0] + da[0] * t, la[1] + da[1] * t
    if math.hypot(wx - center[0], wy - center[1]) > max_reach:
        return ((la[0] + rb[0]) / 2.0, (la[1] + rb[1]) / 2.0)  # shallow wedge
    return (wx, wy)


def _corner_radius(a, b):
    w = min(a["width"], b["width"])
    return max(CORNER_R_MIN, min(CORNER_R_MAX, CORNER_R_FACTOR * w))


def _octagon(j):
    cx, cy = j["center"]
    rad = max(float(j.get("radius") or 2.0), 2.0)
    ring = [(cx + rad * math.cos(k * math.pi / 4.0),
             cy + rad * math.sin(k * math.pi / 4.0)) for k in range(8)]
    return {"ring": round_polygon(ring, 1.5, FILLET_SEGS), "spans": [],
            "wedges": [], "arms": list(j.get("arms") or ())}


def pad_layout(j):
    """JunctionDesc → {"ring", "spans", "wedges", "arms"}.

    ring   — the carriageway polygon, CCW: per arm (CCW by bearing) its right
             then left mouth corner, then the filleted corner points leading to
             the next arm.
    spans  — one (polyline, arm_a, arm_b) per corner, running from arm a's LEFT
             mouth corner to arm b's RIGHT one along the same ring points. Each
             is offset outward to build that corner's curb + footpath.
    wedges — the UNfilleted corner point per corner (None for a through pair);
             markings use it to size each arm's entry throat.
    arms   — the arms in the same CCW order the spans/wedges index into.
    """
    arms = sorted(j.get("arms") or (),
                  key=lambda a: math.atan2(a["dir"][1], a["dir"][0]))
    n = len(arms)
    if n < 2:
        return _octagon(j)

    cx, cy = j["center"]
    mouth_reach = max(math.hypot(a["p"][0] - cx, a["p"][1] - cy) + a["width"]
                      for a in arms)
    wedges, inner = [], []   # per corner k, between arms[k] and arms[k+1]
    for k in range(n):
        a, b = arms[k], arms[(k + 1) % n]
        w = _wedge_corner(a, b, j["center"], mouth_reach * 2.2)
        wedges.append(w)
        if w is None:
            inner.append([])           # through pair → straight edge, no corner
            continue
        la = _mouth_corners(a)[0]
        rb = _mouth_corners(b)[1]
        inner.append(_fillet_corner(la, w, rb, _corner_radius(a, b)))

    ring, spans = [], []
    for k in range(n):
        la, ra = _mouth_corners(arms[k])
        rb = _mouth_corners(arms[(k + 1) % n])[1]
        ring.append(ra)
        ring.append(la)
        ring.extend(inner[k])
        spans.append((_dedupe_open([la] + inner[k] + [rb]),
                      arms[k], arms[(k + 1) % n]))

    ring = _dedupe_open(ring)
    if len(ring) >= 2 and math.hypot(ring[0][0] - ring[-1][0],
                                     ring[0][1] - ring[-1][1]) < 1e-6:
        ring.pop()
    # arms sorted CCW must produce a CCW ring; anything else means the walk
    # self-crossed (arms nearly on top of each other) — take the safe octagon
    if len(ring) < 3 or geom.ring_area_signed(ring) <= 1e-6:
        return _octagon(j)
    return {"ring": ring, "spans": spans, "wedges": wedges, "arms": arms}


# ---- corner curb + footpath bands (offsets of the pad ring) ---------------------

def _arm_frame(a):
    """(curbW, footW) for an arm — roadnet annotates these straight from
    profile.frame_widths, so the corner band is the ribbon's own cross-section.
    Unannotated arms (older callers, hand-built tests) get the residential
    preset."""
    cw, fw = a.get("curb_w"), a.get("foot_w")
    if cw is None or fw is None:
        return (DEFAULT_CURB_W, DEFAULT_FOOT_W)
    return (max(0.0, float(cw)), max(0.0, float(fw)))


def _corner_band(md, pts, a, b, zf):
    """Curb + footpath + skirt around one corner, as offsets of the pad edge.

    Band widths lerp along the span from arm a's preset to arm b's, so both
    ends line up exactly with the ribbon they meet.
    """
    if len(pts) < 2:
        return
    ca, fa = _arm_frame(a)
    cb, fb = _arm_frame(b)
    if max(ca, cb) < 1e-3 and max(fa, fb) < 1e-3:
        return  # two frameless arms (motorway/service): no kerb furniture
    cum = geom.arc_lengths(pts)
    total = cum[-1]
    if total < MIN_CORNER_SPAN:
        return
    t = [c / total for c in cum]
    curb = [geom.lerp(ca, cb, u) for u in t]
    foot = [geom.lerp(fa, fb, u) for u in t]
    # outward = RIGHT of travel along a CCW span → negative offset
    r1 = geom.offset_polyline_var(pts, [-c for c in curb])
    r2 = geom.offset_polyline_var(pts, [-(c + f) for c, f in zip(curb, foot)])

    z_pad = [zf(x, y) + PAD_LIFT for x, y in pts]
    z_t0 = [zf(x, y) + CURB_H for x, y in pts]
    z_t1 = [zf(x, y) + CURB_H for x, y in r1]
    z_t2 = [zf(x, y) + CURB_H for x, y in r2]
    z_b2 = [zf(x, y) - FOUNDATION for x, y in r2]

    _wall(md, pts, z_pad, z_t0, "curb", inward=True)     # kerb face
    _band(md, pts, z_t0, r1, z_t1, "curb")               # kerb top
    _band(md, r1, z_t1, r2, z_t2, "sidewalk")            # footpath
    _wall(md, r2, z_b2, z_t2, "concrete", inward=False)  # outer skirt


# ---- crosswalks + stop lines ------------------------------------------------------

def _quad_local(p, d, s0, s1, t0, t1):
    """Rectangle in arm-local coords (s along dir, t along perp) → world XY."""
    r = _perp(d)

    def w(s, t):
        return (p[0] + d[0] * s + r[0] * t, p[1] + d[1] * s + r[1] * t)

    return [w(s0, t0), w(s1, t0), w(s1, t1), w(s0, t1)]


def _arm_depths(lay):
    """Per-arm depth of the pad "throat": how far the pad reaches inward from
    the mouth before the flanking corner wedges close in. Markings have to fit
    inside it — a stub arm on a cramped junction simply gets none. Measured on
    the raw wedges, not the filleted arcs: the fillet curves away sideways, out
    of the carriageway strip the paint actually occupies."""
    arms, wedges = lay["arms"], lay.get("wedges") or []
    n = len(arms)
    out = []
    for k, a in enumerate(arms):
        p, d = a["p"], a["dir"]
        best = None
        for ci in ((k - 1) % n, k):      # the two corners flanking this arm
            if ci >= len(wedges) or wedges[ci] is None:
                continue
            q = wedges[ci]
            s = (q[0] - p[0]) * d[0] + (q[1] - p[1]) * d[1]
            if best is None or s > best:
                best = s
        out.append(0.0 if best is None else max(0.0, -best))
    return out


def _markings(md, lay, zf):
    for a, depth in zip(lay["arms"], _arm_depths(lay)):
        p, d, w = a["p"], a["dir"], a["width"]
        if a.get("crosswalk"):
            # zebra sits in the throat, one stop-bar's width inside the mouth;
            # stripe count max(3, floor((w−2)/1.6)), centred laterally
            along = min(STRIPE_ALONG, depth - STOP_ZONE - 0.25)
            if along >= MIN_CROSSWALK_ALONG:
                mid = -(STOP_ZONE + along / 2.0)
                n = max(3, int(math.floor((w - 2.0) / CROSSWALK_SPACING)))
                for k in range(n):
                    t = (k - (n - 1) / 2.0) * CROSSWALK_SPACING
                    quad = _quad_local(p, d, mid - along / 2.0, mid + along / 2.0,
                                       t - STRIPE_WIDE / 2.0, t + STRIPE_WIDE / 2.0)
                    _add_top_quad(md, [(x, y, zf(x, y) + MARK_LIFT)
                                       for x, y in quad], "marking_white")
        if a.get("cls") in STOP_CLASSES and depth >= STOP_MIN_DEPTH:
            # driving-side half bar (right-hand traffic): approaching cars are
            # on the −perp(dir) half because dir points AWAY from the junction
            halfw = w / 4.0 - 0.1
            if halfw > 0.02:
                quad = _quad_local(p, d,
                                   -STOP_IN - STOP_THICK / 2.0,
                                   -STOP_IN + STOP_THICK / 2.0,
                                   -w / 4.0 - halfw, -w / 4.0 + halfw)
                _add_top_quad(md, [(x, y, zf(x, y) + MARK_LIFT)
                                   for x, y in quad], "marking_white")


# ---- public entry -------------------------------------------------------------

def build_junction(j, kit=True):
    """JunctionDesc → MeshData (pad + corner bands).

    v0.10 delegates to `junction_kit.build` (roads-v3 §2.4): kerb returns tangent
    to both legs' carriageway edges, a surface welded to every ribbon end with no
    lift, corner bands that are exact offsets of the return, and a pad material
    taken from the legs. `kit=False` keeps the v0.8 path below for A/B renders.

    Markings are no longer emitted here: a stop bar and a zebra belong on the
    approach, before the junction, where the ribbon knows its own crowned graded
    surface — `profile.approach_markings` paints them.
    """
    if kit:
        return junction_kit.build(j)
    return _build_junction_v08(j)


def _build_junction_v08(j):
    """The v0.8 pad: filleted wedge ring, offset corner bands, markings inside
    the pad. Kept for comparison renders; see §1.4 for what it looked like."""
    md = geom.new_meshdata()
    md["uvs"] = []

    zf = pad_plane(j)
    lay = pad_layout(j)
    verts2d, tris = geom.tessellate(lay["ring"])
    base = len(md["verts"])
    md["verts"].extend((x, y, zf(x, y) + PAD_LIFT) for x, y in verts2d)
    for t in tris:
        md["faces"].append([base + t[0], base + t[1], base + t[2]])
        md["mats"].append("asphalt_old")
        # planar world UVs: u,v = x,y metres
        md["uvs"].append([(verts2d[i][0], verts2d[i][1]) for i in t])

    for span, a, b in lay["spans"]:
        _corner_band(md, span, a, b, zf)
    _markings(md, lay, zf)
    return md


# ==============================================================================
if __name__ == "__main__":
    try:
        from . import profile
    except ImportError:
        import profile

    EPS = 1e-6

    def mk(dirs, widths, cls="secondary", z=3.0, zs=None):
        """Build a JunctionDesc the way roadnet.py does (frame-aware trims)."""
        maxw = max(widths)
        radius = 0.58 * maxw
        recs = []
        for d, w in zip(dirs, widths):
            cw, _vw, fw = profile.frame_widths(cls)
            recs.append({"dir": d, "width": float(w), "curb_w": cw,
                         "foot_w": fw,
                         "frame": profile.frame_half(w, cls)})
        # frame wedges between CCW-adjacent arms, exactly as roadnet does
        order = sorted(range(len(recs)),
                       key=lambda i: math.atan2(recs[i]["dir"][1],
                                                recs[i]["dir"][0]))
        need = [0.0] * len(recs)
        for k in range(len(order)):
            ia, ib = order[k], order[(k + 1) % len(order)]
            if ia == ib:
                continue
            da, db = recs[ia]["dir"], recs[ib]["dir"]
            cross = da[0] * db[1] - da[1] * db[0]
            if abs(cross) < 0.12:
                continue
            fa, fb = recs[ia]["frame"], recs[ib]["frame"]
            rx = db[1] * fb + da[1] * fa
            ry = -db[0] * fb - da[0] * fa
            need[ia] = max(need[ia], (rx * db[1] - ry * db[0]) / cross + 0.15)
            need[ib] = max(need[ib], (rx * da[1] - ry * da[0]) / cross + 0.15)
        arms = []
        for k, r in enumerate(recs):
            d, w = r["dir"], r["width"]
            trim = max(max(radius * 0.72, 0.55 * w), need[k])
            arms.append({"p": (d[0] * trim, d[1] * trim), "dir": d,
                         "width": w, "cls": cls, "seg_idx": k, "end": 0,
                         "curb_w": r["curb_w"], "foot_w": r["foot_w"],
                         "z": z if zs is None else zs[k],
                         "crosswalk": cls != "motorway" and w >= 5.0})
        return {"center": (0.0, 0.0), "z": z, "radius": radius,
                "arms": arms, "degree": len(arms)}

    def check_basic(md):
        assert len(md["verts"]) > 0 and len(md["faces"]) > 0
        assert len(md["mats"]) == len(md["faces"])
        assert md["uvs"] is not None and len(md["uvs"]) == len(md["faces"])
        for f, uv in zip(md["faces"], md["uvs"]):
            assert uv is not None and len(uv) == len(f)
        for v in md["verts"]:
            assert all(math.isfinite(c) for c in v), v

    def face_pts(md, fi):
        return [md["verts"][vi] for vi in md["faces"][fi]]

    def face_area(md, fi):
        return geom.ring_area_m2([(p[0], p[1]) for p in face_pts(md, fi)])

    def centroid(md, fi):
        pts = face_pts(md, fi)
        return (sum(p[0] for p in pts) / len(pts),
                sum(p[1] for p in pts) / len(pts))

    def tops(md, mats):
        """Indices of near-horizontal faces with one of these materials."""
        out = []
        for i, m in enumerate(md["mats"]):
            if m not in mats:
                continue
            zs = [p[2] for p in face_pts(md, i)]
            if max(zs) - min(zs) < 0.02:
                out.append(i)
        return out

    # ---- helper unit tests ---------------------------------------------------
    assert point_in_polygon((2, 2), [(0, 0), (4, 0), (4, 4), (0, 4)])
    assert not point_in_polygon((5, 2), [(0, 0), (4, 0), (4, 4), (0, 4)])
    rp = round_polygon([(0, 0), (10, 0), (10, 10), (0, 10)], 2.0, 4)
    assert len(rp) == 4 * (FILLET_SEGS + 1)
    a_sq = geom.ring_area_m2(rp)
    assert 100 - 4 * 2.0 < a_sq < 100, a_sq  # bezier trims < d²/2 per corner
    assert _solve3([[2, 0, 0], [0, 3, 0], [0, 0, 4]], [2, 6, 12]) == [1.0, 2.0, 3.0]
    assert _solve3([[1, 1, 1], [1, 1, 1], [1, 1, 1]], [1, 2, 3]) is None

    # ---- 1. 4-arm 90° junction, widths 7 ------------------------------------
    W = 7.0
    FRAME = profile.frame_half(W, "secondary")     # 3.5 + .05 + .42 + 2.2
    j4 = mk([(1, 0), (0, 1), (-1, 0), (0, -1)], [W] * 4)
    md = build_junction(j4, kit=False)
    check_basic(md)
    assert md == build_junction(j4, kit=False), "determinism"
    z = j4["z"]

    # arms trimmed to the FRAME wedge, not the carriageway one
    for a in j4["arms"]:
        assert abs(math.hypot(*a["p"]) - (FRAME + 0.15)) < 1e-6, a["p"]

    pad_faces = [i for i, m in enumerate(md["mats"]) if m == "asphalt_old"]
    pad_area = sum(face_area(md, i) for i in pad_faces)
    assert 100.0 <= pad_area <= 400.0, pad_area
    for i in pad_faces:  # flat junction → pad plane is level at z + 0.015
        assert all(abs(p[2] - (z + PAD_LIFT)) < EPS for p in face_pts(md, i))

    band = [i for i, m in enumerate(md["mats"])
            if m in ("curb", "sidewalk", "concrete")]
    assert band, "no corner bands emitted"
    curb_lo = math.inf
    for i in band:
        zs = [p[2] for p in face_pts(md, i)]
        assert min(zs) >= z - FOUNDATION - EPS and max(zs) <= z + CURB_H + EPS
        if max(zs) - min(zs) < EPS:            # band tops are all flush at +0.16
            assert abs(zs[0] - (z + CURB_H)) < EPS
        if md["mats"][i] == "curb":
            curb_lo = min(curb_lo, min(zs))
    assert abs(curb_lo - (z + PAD_LIFT)) < EPS  # kerb face starts at the pad

    # THE regression this rewrite exists for: the four corners' footpaths must
    # not overlap each other, and none of them may sit over the carriageway
    # mouth of any arm.
    walks = tops(md, ("sidewalk",))
    assert walks, "no footpath around the corners"
    for i in walks:
        for x, y in [(p[0], p[1]) for p in face_pts(md, i)]:
            for a in j4["arms"]:
                dx, dy = x - a["p"][0], y - a["p"][1]
                s = dx * a["dir"][0] + dy * a["dir"][1]
                r = _perp(a["dir"])
                t = dx * r[0] + dy * r[1]
                assert not (s > 0.01 and abs(t) < a["width"] / 2.0 - 0.01), \
                    f"footpath over the carriageway of arm {a['seg_idx']}"
    # every footpath quad lives in exactly one quadrant (corners don't cross)
    for i in walks:
        cxs = [p[0] for p in face_pts(md, i)]
        cys = [p[1] for p in face_pts(md, i)]
        assert min(cxs) > -0.01 or max(cxs) < 0.01, "footpath straddles x=0"
        assert min(cys) > -0.01 or max(cys) < 0.01, "footpath straddles y=0"

    # corner bands meet the ribbon exactly: at each mouth PLANE the footpath
    # spans the ribbon's own footpath laterals, half+reveal+curb .. +footW
    inner_lat = W / 2.0 + CORNER_CLEAR + 0.42
    outer_lat = inner_lat + 2.2
    for a in j4["arms"]:
        r = _perp(a["dir"])
        lats = []
        for i in walks:
            for p in face_pts(md, i):
                dx, dy = p[0] - a["p"][0], p[1] - a["p"][1]
                if abs(dx * a["dir"][0] + dy * a["dir"][1]) < 1e-9:
                    lats.append(abs(dx * r[0] + dy * r[1]))
        assert lats, f"arm {a['seg_idx']}: no footpath at the mouth plane"
        assert abs(min(lats) - inner_lat) < 1e-6, (min(lats), inner_lat)
        assert abs(max(lats) - outer_lat) < 1e-6, (max(lats), outer_lat)

    marks = [i for i, m in enumerate(md["mats"]) if m == "marking_white"]
    n_stripes = max(3, int(math.floor((W - 2) / 1.6)))  # = 3
    assert len(marks) == 4 * n_stripes + 4, len(marks)  # + 4 stop lines
    for a in j4["arms"]:
        r = _perp(a["dir"])
        stripes = stops = 0
        for i in marks:
            cx_, cy_ = centroid(md, i)
            s = (cx_ - a["p"][0]) * a["dir"][0] + (cy_ - a["p"][1]) * a["dir"][1]
            t = (cx_ - a["p"][0]) * r[0] + (cy_ - a["p"][1]) * r[1]
            if abs(t) > a["width"] / 2.0:
                continue
            assert s < 0.0, "markings must sit ON the pad, not on the ribbon"
            if s < -STOP_ZONE:
                stripes += 1
                assert all(abs(p[2] - (z + MARK_LIFT)) < EPS
                           for p in face_pts(md, i))
            else:
                stops += 1
                assert t < 0.0, "stop line on driving side (−perp)"
        assert stripes >= 3, stripes
        assert stops == 1, stops
    print(f"test 1 (4-arm: pad {pad_area:.0f} m², {len(band)} band faces, "
          f"{len(marks)} marks, trim {FRAME + 0.15:.2f} m) OK")

    # ---- 2. 3-arm T: the through pair gets ONE straight footpath edge --------
    jt = mk([(1, 0), (0, 1), (-1, 0)], [W] * 3)
    mdt = build_junction(jt, kit=False)
    check_basic(mdt)
    tw = tops(mdt, ("sidewalk",))
    assert tw, "T junction has no footpath"
    # the south side (the through pair's corner) is a single straight band that
    # spans the whole junction — it must reach both mouths
    south = [i for i in tw if all(p[1] < 0 for p in face_pts(mdt, i))]
    assert south, "no footpath along the T's through side"
    xs = [p[0] for i in south for p in face_pts(mdt, i)]
    assert max(xs) > jt["arms"][0]["p"][0] - 0.01, "band stops short of the mouth"
    assert min(xs) < -jt["arms"][0]["p"][0] + 0.01
    assert mdt["mats"].count("marking_white") == 3 * n_stripes + 3
    print(f"test 2 (T junction: {len(tw)} footpath quads, straight through "
          f"side spans {min(xs):.1f}..{max(xs):.1f} m) OK")

    # ---- 3. motorway arms: no crosswalks, no stop lines, no kerb furniture ---
    jm = mk([(1, 0), (0, 1), (-1, 0), (0, -1)], [9] * 4, cls="motorway")
    mdm = build_junction(jm, kit=False)
    check_basic(mdm)
    assert mdm["mats"].count("marking_white") == 0
    assert set(mdm["mats"]) == {"asphalt_old"}, set(mdm["mats"])
    print("test 3 (motorway junction: bare pad, no markings) OK")

    # ---- 4. armless junction → octagon pad fallback -------------------------
    j0 = {"center": (5.0, -3.0), "z": 1.0, "radius": 4.0, "arms": [],
          "degree": 0}
    md0 = build_junction(j0, kit=False)
    check_basic(md0)
    assert all(m == "asphalt_old" for m in md0["mats"])
    area0 = sum(face_area(md0, i) for i in range(len(md0["faces"])))
    # regular octagon R=4 has area 2·√2·R² ≈ 45.25; fillets shave a little
    assert 30.0 <= area0 <= 2.0 * math.sqrt(2.0) * 16.0 + EPS, area0
    assert all(abs(v[2] - (1.0 + PAD_LIFT)) < EPS for v in md0["verts"])
    print(f"test 4 (armless octagon pad {area0:.1f} m²) OK")

    # ---- 5. pad ring geometry ------------------------------------------------
    lay = pad_layout(j4)
    h = W / 2.0 + CORNER_CLEAR
    # the four carriageway wedges land exactly on (±3.55, ±3.55): the pad is
    # the PLUS shape they cut, not a blob ballooned out to the mouths
    assert [w for w in lay["wedges"]
            if abs(abs(w[0]) - h) < EPS and abs(abs(w[1]) - h) < EPS] \
        and len(lay["wedges"]) == 4, lay["wedges"]
    ds = [math.hypot(*p) for p in lay["ring"]]
    assert min(ds) < 0.8 * max(ds), (min(ds), max(ds))  # pinched at the corners
    assert abs(max(ds) - math.hypot(FRAME + 0.15, h)) < 1e-6  # mouth corners
    assert len(lay["spans"]) == 4
    for span, a, b in lay["spans"]:
        assert len(span) >= 3, span            # mouth, fillet arc, mouth
        assert span[0] == _mouth_corners(a)[0]
        assert span[-1] == _mouth_corners(b)[1]
    # T junction: the through pair contributes a straight 2-point span
    layt = pad_layout(jt)
    straight = [s for s, _a, _b in layt["spans"] if len(s) == 2]
    assert len(straight) == 1, [len(s) for s, _a, _b in layt["spans"]]
    print("test 5 (pad ring: plus-shaped, 4 filleted spans; T has 1 straight) OK")

    # ---- 6. graded junction: the pad is a plane through the mouths ----------
    jg = mk([(1, 0), (0, 1), (-1, 0), (0, -1)], [W] * 4, z=10.0,
            zs=[10.4, 10.0, 9.6, 10.0])           # 1:15 grade east-west
    zf = pad_plane(jg)
    for a in jg["arms"]:
        assert abs(zf(a["p"][0], a["p"][1]) - a["z"]) < 1e-6, \
            "plane must pass through every mouth of a planar 4-arm set"
    mdg = build_junction(jg, kit=False)
    check_basic(mdg)
    gz = [v[2] for v in mdg["verts"]]
    assert max(gz) > 10.4 and min(gz) < 9.6, (min(gz), max(gz))
    # gradient clamp: a wild mouth height can't tilt the pad past 12 %
    jw = mk([(1, 0), (0, 1), (-1, 0), (0, -1)], [W] * 4, z=0.0,
            zs=[40.0, 0.0, -40.0, 0.0])
    zw = pad_plane(jw)
    grade = abs(zw(1.0, 0.0) - zw(0.0, 0.0))
    assert abs(grade - MAX_PAD_GRADE) < 1e-9, grade
    print("test 6 (pad plane fits mouth grades, clamped at 12 %) OK")

    # ---- 7. mixed widths / classes: bands still meet both ribbons -----------
    jx = mk([(1, 0), (0, 1), (-1, 0)], [14.0, 5.0, 14.0], cls="primary")
    mdx = build_junction(jx, kit=False)
    check_basic(mdx)
    assert tops(mdx, ("sidewalk",)), "mixed-width T lost its footpath"
    for i in tops(mdx, ("sidewalk",)):
        for a in jx["arms"]:
            for p in face_pts(mdx, i):
                dx, dy = p[0] - a["p"][0], p[1] - a["p"][1]
                s = dx * a["dir"][0] + dy * a["dir"][1]
                r = _perp(a["dir"])
                t = dx * r[0] + dy * r[1]
                assert not (s > 0.01 and abs(t) < a["width"] / 2.0 - 0.01), \
                    "footpath over a carriageway on the mixed-width T"
    print("test 7 (14/5/14 primary T: no footpath over any carriageway) OK")

    # ---- 8. skew Y junction stays sane --------------------------------------
    ang = [0.0, 2.3, 4.1]
    jy = mk([(math.cos(t), math.sin(t)) for t in ang], [8.0, 8.0, 6.0])
    mdy = build_junction(jy, kit=False)
    check_basic(mdy)
    assert sum(face_area(mdy, i) for i, m in enumerate(mdy["mats"])
               if m == "asphalt_old") > 40.0
    print("test 8 (skew Y junction) OK")

    print("junctions.py self-tests OK")
