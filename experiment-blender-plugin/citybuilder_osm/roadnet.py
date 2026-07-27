"""roadnet.py — road-network topology for the CityBuilder OSM Blender add-on.

Pure module (no bpy): consumes ``graph["roads"]`` plus an elevation ``Solve``
(elevation.py contract) and emits the SegDesc / JunctionDesc lists that every
downstream mesh generator builds against (SPEC.md "roadnet.py" section; trim /
radius numbers from specs/framed-roads.md §5).

Coordinates: metres, X = east, Y = north, Z = up. Deterministic: no random,
no time — canonical keys are visited in sorted order, roads in index order.
"""
import math

try:
    from . import geom, junction_kit, profile
except ImportError:  # direct `python3 roadnet.py` execution
    import geom
    import junction_kit
    import profile

# ---- SPEC.md / specs/framed-roads.md §5 constants --------------------------
DISC_RADIUS_FACTOR = 0.58   # JunctionDesc radius = 0.58 * max incident width
TRIM_RADIUS_FACTOR = 0.72   # ribbons trim back to radius * 0.72 ("Lego rule")
ARM_WIDTH_FACTOR = 0.55     # ...but never closer than 0.55 * the arm's width
CLUSTER_TRIM_PAD = 0.4      # extra margin past a cluster member node (m)
PASS_THROUGH_DOT = -0.866   # cos 150°: away-dirs this anti-parallel = through-road
PASS_THROUGH_RATIO = 1.35   # max width ratio for a pass-through joint
DENSIFY_STEP = 8.0          # max station spacing after trim (2-pt OSM bridges rely on it)
MIN_REMAIN = 1.0            # remaining length under this after trims → internal
CROSSWALK_MIN_W = 5.0       # arm crosswalk: cls != motorway and width >= 5
LANE_W = profile.LANE_W     # nominal lane width (framed-roads §1), lanes fallback

# ---- frame-aware trim (junction kit v0.8) ----------------------------------
# The "Lego rule" above only clears the CARRIAGEWAY. Footpaths stick out
# another ~2.5 m per side, so at a 4-way crossing the four ribbons' footpaths
# used to overlap in the corners and render as a cross of pavement laid over
# the asphalt. Each arm is now pulled back to where its own frame edge meets
# the neighbouring arm's frame edge (the osm2streets wedge, computed on the
# FULL cross-section) — the corner is then filled once, by junctions.py.
FRAME_CLEAR = 0.15        # extra gap between two neighbouring arm frames (m)
SKEW_TRIM_CAP = 2.8       # wedge trim ceiling, as a multiple of the frame half
PARALLEL_CROSS = 0.12     # |dir_a × dir_b| below this = through pair, no corner
MIN_KEEP = 2.5            # ribbon length that must survive both trims (m)
# ---- room for a real kerb return (roads-v3 §2.4) -----------------------------
# A tangent arc of radius R needs ~R metres of straight carriageway edge between
# the carriageway wedge and the mouth, or it gets clamped to a notch.
RETURN_ROOM = 0.8         # trim = carriageway wedge + this x design radius
RETURN_TRIM_CAP = 1.6     # ... never past this many frame halves

# ---- junction consolidation (roads-v3 §2.6) ---------------------------------
# Two junction nodes whose pads would touch are one junction. Reach is the
# widest incident frame half, i.e. how far the pad really extends.
JUNCTION_MERGE_FACTOR = 0.95   # merge when centre distance <= this * (reach sum)
JUNCTION_MERGE_MIN = 6.0       # ... and always merge closer than this (m)
JUNCTION_MERGE_SPAN = 40.0     # reject a merge that sprawls past this bbox diagonal
JUNCTION_MERGE_DZ = 2.5        # never merge across more height than this (m)


def _frame_wedge(a, b, key="frame"):
    """Where arm a's LEFT edge crosses arm b's RIGHT edge, at half-width `key`.

    a and b are cyclically adjacent arms (b counter-clockwise of a), each a
    dict with "dir" (unit, away from the junction) and the named half-width
    ("frame" = the finished cross-section, "half" = carriageway + reveal).
    Returns (t_a, t_b): distances from the junction centre along each arm at
    which the two edges stop overlapping, or None for a near-parallel through
    pair (which has no corner at all).
    """
    da, db = a["dir"], b["dir"]
    cross = da[0] * db[1] - da[1] * db[0]
    if abs(cross) < PARALLEL_CROSS:
        return None
    fa, fb = a[key], b[key]
    # perp(d) = (dy, −dx) is the RIGHT side; a's left edge runs through
    # −perp(da)·fa, b's right edge through +perp(db)·fb (both from the centre).
    rx = db[1] * fb + da[1] * fa
    ry = -db[0] * fb - da[0] * fa
    t = (rx * db[1] - ry * db[0]) / cross
    u = (rx * da[1] - ry * da[0]) / cross
    cap = SKEW_TRIM_CAP * max(fa, fb)
    return (max(0.0, min(t, cap)), max(0.0, min(u, cap)))


def _return_room(a, b):
    """Trim each of two adjacent arms needs so a real kerb return fits.

    A kerb return is an arc tangent to both legs' carriageway edges, so it needs
    ~R metres of straight edge between the carriageway wedge and the mouth. The
    frame wedge alone left 2.35 m on a 7 m street, which clamps a 5 m design
    radius down to 2.2 m — a notch rather than a corner. Returns (need_a,
    need_b) measured from the junction centre, capped at RETURN_TRIM_CAP frame
    halves so a wide arterial cannot balloon its pad without limit.
    """
    wedge = _frame_wedge(a, b, "half")
    if wedge is None:
        return None
    r = min(junction_kit.RETURN_R.get(a.get("cls"), junction_kit.RETURN_R_DEFAULT),
            junction_kit.RETURN_R.get(b.get("cls"), junction_kit.RETURN_R_DEFAULT))
    room = RETURN_ROOM * r
    return (min(wedge[0] + room, RETURN_TRIM_CAP * a["frame"]),
            min(wedge[1] + room, RETURN_TRIM_CAP * b["frame"]))


def node_key(p):
    """Half-metre-snap node key — the SPEC-global key everyone shares."""
    return f"{round(p[0] * 2)},{round(p[1] * 2)}"


def _is_junction(recs, is_cluster):
    """Does this canonical node need a junction (pad + trims)?

    A cluster always does. Otherwise: degree 1 is a dead end (no trim), and
    degree 2 is a junction only when it is NOT a pass-through joint — two
    near-anti-parallel arms of similar width are just one road continuing.
    """
    if is_cluster:
        return True
    if len(recs) < 2:
        return False
    if len(recs) == 2:
        a, b = recs
        dot = a["dir"][0] * b["dir"][0] + a["dir"][1] * b["dir"][1]
        wa, wb = a["width"], b["width"]
        ratio = max(wa, wb) / max(1e-6, min(wa, wb))
        if dot <= PASS_THROUGH_DOT and ratio <= PASS_THROUGH_RATIO:
            return False
    return True


def _arm_needs(recs, internal):
    """Per-arm trim need (metres from the junction centre) for one node's recs.

    The CCW walk over the arms that actually render: each cyclically adjacent
    pair must clear each other's frames (FRAME_CLEAR) and leave room for a kerb
    return. Cluster-internal edges are skipped — they render no ribbon, so their
    phantom frame would only shadow the real arm beside them.
    """
    need = [0.0] * len(recs)
    order = sorted((i for i, r in enumerate(recs)
                    if r["road_idx"] not in internal),
                   key=lambda i: math.atan2(recs[i]["dir"][1],
                                            recs[i]["dir"][0]))
    m = len(order)
    if m < 2:
        return need
    for k in range(m):
        ia, ib = order[k], order[(k + 1) % m]
        if ia == ib:
            continue
        wedge = _frame_wedge(recs[ia], recs[ib])
        if wedge is not None:
            need[ia] = max(need[ia], wedge[0] + FRAME_CLEAR)
            need[ib] = max(need[ib], wedge[1] + FRAME_CLEAR)
        room = _return_room(recs[ia], recs[ib])
        if room is not None:
            need[ia] = max(need[ia], room[0])
            need[ib] = max(need[ib], room[1])
    return need


def _merge_junction_keys(cand, clusters, solve, pts_of):
    """Union-find merge of junction nodes whose pads would overlap.

    cand: {canonical key: [endpoint recs]}. Returns a list of groups,
    [{"keys": [canonical...], "is_cluster": bool}], deterministic (groups in
    sorted-first-key order, keys sorted inside each group).

    A node's reach is its widest incident FRAME half — the distance its pad
    actually extends — so the test is "would these two pads touch". Guards:
    a merged group may not sprawl past MERGE_SPAN, may not span more than
    MERGE_DZ vertically, and may not mix a bridge node with a ground node
    (that is a road passing over another, not a junction).
    """
    info = {}
    for canon, recs in cand.items():
        pos = [r["pos"] for r in recs]
        cx = sum(p[0] for p in pos) / len(pos)
        cy = sum(p[1] for p in pos) / len(pos)
        z = solve.node_z.get(canon)
        if z is None:
            z = solve.z_at(recs[0]["pos"])
        info[canon] = {
            "c": (cx, cy),
            "reach": max(r["frame"] for r in recs),
            "z": float(z),
            "bridge": any(r["bridge"] for r in recs),
        }

    parent = {k: k for k in cand}
    span_box = {k: (info[k]["c"][0], info[k]["c"][1],
                    info[k]["c"][0], info[k]["c"][1]) for k in cand}

    def find(k):
        root = k
        while parent[root] != root:
            root = parent[root]
        while parent[k] != root:
            parent[k], k = root, parent[k]
        return root

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        ba, bb = span_box[ra], span_box[rb]
        box = (min(ba[0], bb[0]), min(ba[1], bb[1]),
               max(ba[2], bb[2]), max(ba[3], bb[3]))
        if math.hypot(box[2] - box[0], box[3] - box[1]) > JUNCTION_MERGE_SPAN:
            return
        root, child = (ra, rb) if ra < rb else (rb, ra)
        parent[child] = root
        span_box[root] = box

    # Rule 1 — the road between two junctions has no ribbon left.
    # This is the test that matters and it is exact: take each node's own
    # pre-merge trim need, and if the two trims plus MIN_KEEP exceed the length
    # of the road that joins them, the two pads meet or overlap, so they are one
    # junction. A radius-only proximity rule cannot express this (pads reach far
    # along their arms and barely at all sideways) and either left overlapping
    # pads or merged junctions a whole block apart.
    reach_along = {}     # (canon, road_idx, end) -> trim estimate
    for canon, recs in cand.items():
        need = _arm_needs(recs, solve.internal)
        for r, nd in zip(recs, need):
            base = max(DISC_RADIUS_FACTOR * max(x["width"] for x in recs)
                       * TRIM_RADIUS_FACTOR,
                       ARM_WIDTH_FACTOR * r["width"])
            reach_along[(canon, r["road_idx"], r["end"])] = max(base, nd)

    by_road = {}
    for canon, recs in cand.items():
        for r in recs:
            by_road.setdefault(r["road_idx"], []).append((canon, r["end"]))
    pairs = []
    for road_idx, ends in sorted(by_road.items()):
        if len(ends) != 2:
            continue
        (ca, ea), (cb, eb) = ends
        if ca == cb:
            continue
        pts = pts_of[road_idx] if road_idx < len(pts_of) else None
        if not pts or len(pts) < 2:
            continue
        length = geom.arc_lengths(pts)[-1]
        ta = reach_along.get((ca, road_idx, ea), 0.0)
        tb = reach_along.get((cb, road_idx, eb), 0.0)
        if ta + tb + MIN_KEEP <= length:
            continue                       # a real block survives between them
        ia, ib = info[ca], info[cb]
        if abs(ia["z"] - ib["z"]) > JUNCTION_MERGE_DZ:
            continue
        if ia["bridge"] != ib["bridge"]:
            continue
        pairs.append((round(length, 6), min(ca, cb), max(ca, cb)))

    # Rule 2 — two nodes closer than JUNCTION_MERGE_MIN with no road between
    # them at all (mapping noise: a node pair 30 cm apart).
    grid = geom.SpatialGrid(cell=max(8.0, JUNCTION_MERGE_MIN * 2.0))
    for canon in sorted(cand):
        c = info[canon]["c"]
        grid.insert_segment(c, c, canon, pad=JUNCTION_MERGE_MIN)
    seen = set()
    for a in sorted(cand):
        ia = info[a]
        for b in grid.query(ia["c"][0], ia["c"][1], pad=JUNCTION_MERGE_MIN):
            if b == a:
                continue
            key = (a, b) if a < b else (b, a)
            if key in seen:
                continue
            seen.add(key)
            ib = info[b]
            d = math.hypot(ib["c"][0] - ia["c"][0], ib["c"][1] - ia["c"][1])
            if d > JUNCTION_MERGE_MIN:
                continue
            if abs(ia["z"] - ib["z"]) > JUNCTION_MERGE_DZ:
                continue
            if ia["bridge"] != ib["bridge"]:
                continue
            pairs.append((round(d, 6), key[0], key[1]))

    for _d, a, b in sorted(pairs):
        union(a, b)

    groups = {}
    for k in sorted(cand):
        groups.setdefault(find(k), []).append(k)
    out = []
    for root in sorted(groups):
        keys = sorted(groups[root])
        out.append({"keys": keys,
                    "is_cluster": len(keys) > 1 or any(k in clusters for k in keys)})
    return out


def _end_dir(pts, end):
    """Unit vector at endpoint `end` (0|1) pointing away from it, into the line."""
    seq = pts if end == 0 else pts[::-1]
    ox, oy = seq[0]
    for q in seq[1:]:  # skip coincident points until a real direction appears
        dx, dy = q[0] - ox, q[1] - oy
        ln = math.hypot(dx, dy)
        if ln > 1e-9:
            return (dx / ln, dy / ln)
    return (1.0, 0.0)  # degenerate polyline — any unit vector


def _point_at(pts, cum, d):
    """Interpolated point at arc distance d along the polyline."""
    d = max(0.0, min(cum[-1], d))
    for i in range(1, len(cum)):
        if cum[i] >= d:
            span = cum[i] - cum[i - 1]
            t = 0.0 if span <= 1e-12 else (d - cum[i - 1]) / span
            ax, ay = pts[i - 1]
            bx, by = pts[i]
            return (ax + (bx - ax) * t, ay + (by - ay) * t)
    return pts[-1]


def _trim_polyline(pts, t0, t1):
    """Arc-length trim: cut t0 off the start and t1 off the end, interpolating
    the cut points (never just dropping vertices). Caller guarantees enough
    length remains (MIN_REMAIN check happens before this)."""
    cum = geom.arc_lengths(pts)
    d0, d1 = t0, cum[-1] - t1
    out = [_point_at(pts, cum, d0)]
    for i in range(len(pts)):  # keep originals strictly between the cuts
        if d0 + 1e-6 < cum[i] < d1 - 1e-6:
            out.append(pts[i])
    out.append(_point_at(pts, cum, d1))
    return out


def build_network(roads, solve, framed=True):
    """roads (graph["roads"]) + elevation Solve → {"segments": [SegDesc],
    "junctions": [JunctionDesc]} per SPEC.md. segments[i] corresponds to
    roads[i] (seg_idx == road_idx), internal ones flagged, never dropped.

    `framed` mirrors the build's "Framed roads" toggle: with frames off every
    arm's footprint is just its carriageway, so junctions trim back the classic
    "Lego rule" distance instead of the wider frame wedge."""
    # ---- 1. node → incident map from segment ENDPOINTS ONLY ----------------
    incidents = {}   # canonical key -> [endpoint record]
    pts_of = []      # cached float-tuple polylines per road
    for road_idx, road in enumerate(roads):
        pts = [(float(p[0]), float(p[1])) for p in (road.get("pts") or [])]
        pts_of.append(pts)
        if len(pts) < 2:
            continue  # degenerate — cannot form an arm
        w = float(road.get("width") or 7.0)
        cls = road.get("class") or "residential"
        surface = road.get("surface")
        bridge = bool(road.get("bridge"))
        curb_w, _verge_w, foot_w = profile.frame_widths(cls, surface, framed,
                                                        bridge)
        for end in (0, 1):
            p = pts[0] if end == 0 else pts[-1]
            incidents.setdefault(solve.key_of(p), []).append({
                "road_idx": road_idx, "end": end, "pos": p,
                "raw": node_key(p), "width": w,
                "cls": cls, "surface": surface, "bridge": bridge,
                "curb_w": curb_w, "foot_w": foot_w,
                # footprint the neighbouring arms must clear (lawn is already
                # tapered to nothing at a mouth, so at_junction=True)
                "frame": profile.frame_half(w, cls, surface, framed, bridge),
                # carriageway + reveal: the edge a kerb return is tangent to
                "half": w / 2.0 + profile.REVEAL_W,
                "dir": _end_dir(pts, end),   # away from the node (pre-trim)
            })

    # canonical keys that are consolidation clusters (derived from solve.alias)
    clusters = {canon for raw, canon in (solve.alias or {}).items() if raw != canon}

    # ---- 2. junction detection + per-arm trim distances ---------------------
    # 2a. which canonical nodes are junctions at all?
    cand = {}
    for canon in sorted(incidents):
        recs = incidents[canon]
        if _is_junction(recs, canon in clusters):
            cand[canon] = recs

    # 2b. merge junctions whose PADS would overlap into one compound junction.
    # elevation.solve clusters too, but only over drivable nodes and on a
    # carriageway-sized disc (0.58 x width). A pad reaches out to the frame, so
    # two nodes 12 m apart on a 7 m street have touching pads with a 20 cm
    # ribbon stranded between them — 431 such pairs on the Prague tile.
    merged = _merge_junction_keys(cand, clusters, solve, pts_of)

    junctions = []
    trims = {}  # (road_idx, end) -> (junction index, trim metres)
    for group in merged:
        recs = [r for canon in group["keys"] for r in incidents[canon]]
        degree = len(recs)
        is_cluster = group["is_cluster"]
        # junction center = mean of member node positions; members are
        # reconstructed from endpoints sharing the canonical key, deduped by
        # raw half-metre key so a busy node doesn't outweigh a quiet one.
        by_raw = {}
        for r in recs:
            by_raw.setdefault(r["raw"], []).append(r["pos"])
        members = [(sum(p[0] for p in ps) / len(ps), sum(p[1] for p in ps) / len(ps))
                   for ps in by_raw.values()]
        cx = sum(m[0] for m in members) / len(members)
        cy = sum(m[1] for m in members) / len(members)
        radius = DISC_RADIUS_FACTOR * max(r["width"] for r in recs)
        jz = None
        for canon in group["keys"]:
            jz = solve.node_z.get(canon)
            if jz is not None:
                break
        if jz is None:
            jz = solve.z_at(recs[0]["pos"])
        j_index = len(junctions)

        # frames must not overlap and every corner needs kerb-return room
        need = _arm_needs(recs, solve.internal)

        for i, r in enumerate(recs):
            d_c = math.hypot(r["pos"][0] - cx, r["pos"][1] - cy)
            if is_cluster:
                # framed-roads §5 cluster rule: centroid→member distance
                # + 0.4 m pad + arm-width share (arc-walked from the endpoint)
                base = d_c + CLUSTER_TRIM_PAD + ARM_WIDTH_FACTOR * r["width"]
            else:
                base = max(radius * TRIM_RADIUS_FACTOR,
                           ARM_WIDTH_FACTOR * r["width"])
            # wedges are measured from the junction CENTRE, trims from the
            # road endpoint — add the offset back for consolidated clusters
            trims[(r["road_idx"], r["end"])] = (j_index,
                                                max(base, need[i] + d_c), base)
        junctions.append({"center": (cx, cy), "z": float(jz), "radius": radius,
                          "arms": [], "degree": degree,
                          "nodes": len(members), "keys": list(group["keys"])})

    # ---- 2b. short blocks: give back the frame SURPLUS (never the "Lego rule"
    # base) until MIN_KEEP metres of ribbon survive. Wide frames on a tight
    # grid would otherwise trim whole blocks away and leave holes between the
    # pads; a block the base rule already consumes still goes internal below.
    for road_idx, pts in enumerate(pts_of):
        if len(pts) < 2:
            continue
        e0 = trims.get((road_idx, 0))
        e1 = trims.get((road_idx, 1))
        t0, b0 = (e0[1], e0[2]) if e0 else (0.0, 0.0)
        t1, b1 = (e1[1], e1[2]) if e1 else (0.0, 0.0)
        surplus = (t0 - b0) + (t1 - b1)
        if surplus <= 1e-9:
            continue
        total = geom.arc_lengths(pts)[-1]
        if total - t0 - t1 >= MIN_KEEP:
            continue
        k = max(0.0, min(1.0, (total - MIN_KEEP - b0 - b1) / surplus))
        if e0:
            trims[(road_idx, 0)] = (e0[0], b0 + (t0 - b0) * k, b0)
        if e1:
            trims[(road_idx, 1)] = (e1[0], b1 + (t1 - b1) * k, b1)

    # ---- 3. segments: trim → densify → elevation profile → arms ------------
    segments = []
    for road_idx, road in enumerate(roads):
        pts = pts_of[road_idx]
        w = float(road.get("width") or 7.0)
        cls = road.get("class") or "residential"
        surface = road.get("surface")
        is_bridge = bool(road.get("bridge"))
        curb_w, _vw, foot_w = profile.frame_widths(cls, surface, framed,
                                                   is_bridge)
        lanes = road.get("lanes") or max(1, int(round(w / LANE_W)))
        j0, t0 = trims.get((road_idx, 0), (None, 0.0, 0.0))[:2]
        j1, t1 = trims.get((road_idx, 1), (None, 0.0, 0.0))[:2]
        seg = {
            "road_idx": road_idx, "cls": cls, "width": w, "lanes": int(lanes),
            "oneway": bool(road.get("oneway")), "bridge": bool(road.get("bridge")),
            "layer": int(road.get("layer") or 0), "name": road.get("name"),
            "surface": road.get("surface"),
            "pts": pts, "elev": [],
            "j_start": j0, "j_end": j1,
            "internal": road_idx in solve.internal,
        }
        segments.append(seg)
        if len(pts) < 2:
            seg["internal"] = True
            seg["elev"] = [float(solve.z_at(p)) for p in pts]
            continue
        total = geom.arc_lengths(pts)[-1]
        if not seg["internal"] and total - t0 - t1 < MIN_REMAIN:
            seg["internal"] = True  # trims consume it — the pad is its surface
        if seg["internal"]:
            final, _ = geom.densify_polyline(pts, DENSIFY_STEP)
            seg["pts"] = final
            seg["elev"] = list(solve.profile(road_idx, geom.arc_lengths(final)))
            continue  # no ribbon → no arms
        trimmed = _trim_polyline(pts, t0, t1)
        final, _ = geom.densify_polyline(trimmed, DENSIFY_STEP)
        seg["pts"] = final
        # profile expects cum over the FINAL (trimmed + densified) pts
        seg["elev"] = list(solve.profile(road_idx, geom.arc_lengths(final)))
        for end, jidx in ((0, j0), (1, j1)):
            if jidx is None:
                continue
            p = final[0] if end == 0 else final[-1]
            junctions[jidx]["arms"].append({
                "p": p,                       # trimmed mouth ON the centerline
                "dir": _end_dir(final, end),  # unit, away from the junction
                "width": w, "cls": cls,
                "seg_idx": road_idx, "end": end,
                "crosswalk": cls != "motorway" and w >= CROSSWALK_MIN_W,
                # junction_kit wraps the ribbon's own cross-section around the
                # corner, so it needs the same band widths and the mouth's
                # surface height (the pad surface is welded through these).
                "curb_w": curb_w, "foot_w": foot_w,
                "z": float(seg["elev"][0] if end == 0 else seg["elev"][-1]),
                # ... and the leg's own paving/lane facts: the pad material
                # follows the dominant leg surface (a cobbled old town must not
                # get asphalt pads) and approach markings need the lane count
                "surface": surface, "lanes": int(lanes),
                "oneway": bool(seg["oneway"]),
                "frame": profile.frame_half(w, cls, surface, framed,
                                            seg["bridge"]),
            })
    return {"segments": segments, "junctions": junctions}


# ============================================================================
# Self-tests — python3 roadnet.py (no bpy, no elevation.py dependency)
# ============================================================================
if __name__ == "__main__":
    class StubSolve:
        """Minimal Solve: flat z=0, identity alias unless told otherwise,
        profile returns zeros and records what cum it was handed."""

        def __init__(self, alias=None, internal=None):
            self.alias = dict(alias or {})
            self.internal = set(internal or ())
            self.node_z = {}
            self.calls = []  # (road_idx, cum tuple)

        def key_of(self, pt):
            k = node_key(pt)
            return self.alias.get(k, k)

        def z_at(self, pt):
            return 0.0

        def profile(self, road_idx, cum):
            self.calls.append((road_idx, tuple(cum)))
            return [0.0] * len(cum)

    def road(pts, width=7.0, cls="residential", **kw):
        r = {"class": cls, "width": width, "pts": pts, "id": len(pts)}
        r.update(kw)
        return r

    SEG_KEYS = ("road_idx", "cls", "width", "lanes", "oneway", "bridge", "layer",
                "name", "surface", "pts", "elev", "j_start", "j_end", "internal")
    ARM_KEYS = ("p", "dir", "width", "cls", "seg_idx", "end", "crosswalk")
    J_KEYS = ("center", "z", "radius", "arms", "degree")

    def check_invariants(net, roads):
        segs, js = net["segments"], net["junctions"]
        assert len(segs) == len(roads), "one SegDesc per road, in order"
        for si, s in enumerate(segs):
            for k in SEG_KEYS:
                assert k in s, f"SegDesc missing {k}"
            assert s["road_idx"] == si
            assert len(s["elev"]) == len(s["pts"]), "elev aligned with pts"
            for (x, y), z in zip(s["pts"], s["elev"]):
                assert all(math.isfinite(v) for v in (x, y, z)), "NaN/inf leak"
            if len(s["pts"]) >= 2:  # densify invariant (internal segs too)
                for a, b in zip(s["pts"], s["pts"][1:]):
                    assert math.hypot(b[0] - a[0], b[1] - a[1]) <= DENSIFY_STEP + 1e-6
            for jk in ("j_start", "j_end"):
                assert s[jk] is None or 0 <= s[jk] < len(js)
        for j in js:
            for k in J_KEYS:
                assert k in j, f"JunctionDesc missing {k}"
            assert math.isfinite(j["z"]) and j["radius"] > 0
            for a in j["arms"]:
                for k in ARM_KEYS:
                    assert k in a, f"arm missing {k}"
                dl = math.hypot(a["dir"][0], a["dir"][1])
                assert abs(dl - 1.0) < 1e-6, "arm dir must be unit length"
                vx = a["p"][0] - j["center"][0]
                vy = a["p"][1] - j["center"][1]
                assert a["dir"][0] * vx + a["dir"][1] * vy > 0, "dir points away"
                s = segs[a["seg_idx"]]
                mouth = s["pts"][0] if a["end"] == 0 else s["pts"][-1]
                assert mouth == a["p"], "arm mouth sits on the centerline end"

    def seg_len(s):
        return geom.arc_lengths(s["pts"])[-1]

    def frames_disjoint(j, framed=True):
        """No two arms' finished cross-sections may overlap — the invariant the
        frame-aware trim exists to guarantee. Each arm mouth is sampled as the
        rectangle [mouth, mouth+40 m] × ±frame_half."""
        arms = j["arms"]
        for i in range(len(arms)):
            for k in range(i + 1, len(arms)):
                a, b = arms[i], arms[k]
                fa = profile.frame_half(a["width"], a["cls"], framed=framed)
                fb = profile.frame_half(b["width"], b["cls"], framed=framed)
                for step in range(0, 400):
                    s = step * 0.1
                    px = a["p"][0] + a["dir"][0] * s
                    py = a["p"][1] + a["dir"][1] * s
                    for t in (-fa + 0.02, 0.0, fa - 0.02):
                        r = (a["dir"][1], -a["dir"][0])
                        qx, qy = px + r[0] * t, py + r[1] * t
                        dx, dy = qx - b["p"][0], qy - b["p"][1]
                        sb = dx * b["dir"][0] + dy * b["dir"][1]
                        rb = (b["dir"][1], -b["dir"][0])
                        tb = dx * rb[0] + dy * rb[1]
                        assert not (sb > 0.02 and abs(tb) < fb - 0.02), \
                            (f"arm {a['seg_idx']} frame overlaps arm "
                             f"{b['seg_idx']} at ({qx:.2f}, {qy:.2f})")

    # ---- test 0: the frame wedge itself ------------------------------------
    ea = {"dir": (1.0, 0.0), "frame": 6.0}
    no = {"dir": (0.0, 1.0), "frame": 6.0}
    we = {"dir": (-1.0, 0.0), "frame": 6.0}
    assert _frame_wedge(ea, no) == (6.0, 6.0), _frame_wedge(ea, no)
    assert _frame_wedge(ea, we) is None, "through pair has no corner"
    wide = {"dir": (0.0, 1.0), "frame": 10.0}
    assert _frame_wedge(ea, wide) == (10.0, 6.0)   # each clears the OTHER frame
    print("test 0 (frame wedge: 90° exact, through pair None) OK")

    # ---- test 1: + junction of four width-7 roads --------------------------
    roads1 = [
        road([(0, 0), (60, 0)]),               # end 0 at junction
        road([(0, 0), (-60, 0)]),              # end 0 at junction
        road([(0, 60), (0, 0)]),               # end 1 at junction
        road([(0, 0), (0, -60)], cls="motorway"),  # crosswalk must be False
    ]
    sv = StubSolve()
    net = build_network(roads1, sv)
    check_invariants(net, roads1)
    assert len(net["junctions"]) == 1, "four endpoints at one node = 1 junction"
    j = net["junctions"][0]
    assert j["degree"] == 4 and len(j["arms"]) == 4
    assert abs(j["radius"] - 0.58 * 7) < 1e-9
    assert abs(j["center"][0]) < 1e-9 and abs(j["center"][1]) < 1e-9
    lego = max(0.58 * 7 * 0.72, 7 * 0.55)              # the old rule: 3.85
    f_res = profile.frame_half(7, "residential")       # 3.5+.05+.40+1.8 = 5.75
    f_mot = profile.frame_half(7, "motorway")          # frameless → 3.5
    # Trim is now the larger of the frame wedge (frames must not overlap) and the
    # kerb-return room (roads-v3 §2.4: a tangent arc needs straight edge before
    # the mouth). For four 7 m arms at 90°:
    #   frame wedge   = 5.75 + 0.15                       = 5.90
    #   return room   = carriageway wedge 3.55 + 0.8 x 5.0 = 7.55  (cap 9.2)
    # The motorway arm is frameless, so its cap is 1.6 x 3.5 = 5.60 and the frame
    # wedge against its residential neighbours wins at 5.90.
    cw_wedge = 7 / 2.0 + profile.REVEAL_W               # 3.55
    want_res = cw_wedge + RETURN_ROOM * junction_kit.RETURN_R["residential"]
    want_mot = f_res + FRAME_CLEAR
    assert abs(want_res - 7.55) < 1e-9 and abs(want_mot - 5.90) < 1e-9
    for a in j["arms"]:
        want = want_mot if a["cls"] == "motorway" else want_res
        assert abs(math.hypot(*a["p"]) - want) < 1e-6, (a["cls"], a["p"], want)
        assert want > lego, "trim must exceed the carriageway-only rule"
        # the return that now fits is a corner, not a notch
        avail = math.hypot(*a["p"]) - cw_wedge
        assert avail >= 2.0, avail
    assert f_mot < f_res  # sanity: frameless arms are narrower
    for s in net["segments"]:
        assert not s["internal"]
    frames_disjoint(j)
    assert [a["crosswalk"] for a in j["arms"]].count(False) == 1  # the motorway
    # arms carry the band widths + mouth height junction_kit builds from
    for a in j["arms"]:
        assert a["z"] == 0.0 and "curb_w" in a and "foot_w" in a
        assert "surface" in a and "lanes" in a and "frame" in a
        if a["cls"] == "motorway":
            assert a["curb_w"] == 0.0 and a["foot_w"] == 0.0
        else:
            assert a["curb_w"] > 0.0 and a["foot_w"] > 0.0
    # profile got cum over the FINAL pts: starts at 0, ends at trimmed length
    trim_of = {0: want_res, 1: want_res, 2: want_res, 3: want_mot}
    for ri, cum in sv.calls:
        assert cum[0] == 0.0 and abs(cum[-1] - (60 - trim_of[ri])) < 1e-6, \
            (ri, cum[-1])
        assert all(b > a for a, b in zip(cum, cum[1:])), "cum monotone"
    print(f"test 1 (+ junction: trim {want_res:.2f} m residential / "
          f"{want_mot:.2f} m frameless vs Lego {lego:.2f} m, frames disjoint) OK")

    # ---- test 1b: framed=False keeps corners but no kerb furniture ----------
    # A kerb return rounds the CARRIAGEWAY edge, which exists whether or not the
    # street carries a frame, so unframed junctions get corners too — capped at
    # RETURN_TRIM_CAP x the carriageway half (1.6 x 3.5 = 5.60) rather than the
    # old "Lego rule" 3.85, which left no room for any radius at all.
    net_nf = build_network(roads1, StubSolve(), framed=False)
    jnf = net_nf["junctions"][0]
    want_nf = RETURN_TRIM_CAP * profile.frame_half(7, "residential", framed=False)
    assert abs(want_nf - 5.60) < 1e-9
    for a in jnf["arms"]:
        assert abs(math.hypot(*a["p"]) - want_nf) < 1e-6, a["p"]
        assert a["curb_w"] == 0.0 and a["foot_w"] == 0.0
        assert math.hypot(*a["p"]) > lego, "still clears the old Lego rule"
    frames_disjoint(jnf, framed=False)
    print(f"test 1b (framed=False: no kerb furniture, corner room "
          f"{want_nf:.2f} m) OK")

    # ---- test 2: straight 2-way chain through a shared node = no junction --
    roads2 = [
        road([(-50, 0), (0, 0)]),
        road([(0, 0), (50, 0)]),
        road([(200, 0), (300, 0)], bridge=True),  # isolated 2-pt bridge
    ]
    net = build_network(roads2, StubSolve())
    check_invariants(net, roads2)
    assert len(net["junctions"]) == 0, "pass-through joint is not a junction"
    for s in net["segments"][:2]:
        assert s["j_start"] is None and s["j_end"] is None
        assert abs(seg_len(s) - 50) < 1e-9, "no trim at a pass-through"
    assert net["segments"][0]["pts"][0] == (-50.0, 0.0)
    assert net["segments"][1]["pts"][-1] == (50.0, 0.0)
    br = net["segments"][2]
    assert br["bridge"] and len(br["pts"]) >= 13, "2-pt bridge densified to <=8 m"
    print("test 2 (chain pass-through + bridge densify) OK")

    # ---- test 2b: degree-2 width mismatch (14 vs 5) IS a junction ----------
    roads2b = [
        road([(-60, 0), (0, 0)], width=14, cls="primary"),
        road([(0, 0), (60, 0)], width=5),
    ]
    net = build_network(roads2b, StubSolve())
    check_invariants(net, roads2b)
    assert len(net["junctions"]) == 1, "ratio 2.8 > 1.35 breaks pass-through"
    assert net["junctions"][0]["degree"] == 2
    print("test 2b (width-mismatch joint becomes junction) OK")

    # ---- test 3: T, wide 14 through + narrow 5 — trim respects max width ---
    roads3 = [
        road([(-60, 0), (0, 0)], width=14, cls="primary"),
        road([(0, 0), (60, 0)], width=14, cls="primary"),
        road([(0, 0), (0, 60)], width=5),
    ]
    net = build_network(roads3, StubSolve())
    check_invariants(net, roads3)
    assert len(net["junctions"]) == 1
    j = net["junctions"][0]
    assert abs(j["radius"] - 0.58 * 14) < 1e-9
    # the wide through arms only have to clear the NARROW stem's frame, and the
    # stem has to clear theirs — asymmetric, which the old radius rule couldn't
    # express (it trimmed everything by the widest arm)
    f_wide = profile.frame_half(14, "primary")     # 7 + .05 + .45 + 2.4 = 9.9
    f_narrow = profile.frame_half(5, "residential")  # 2.5 + .05 + .40 + 1.8
    wide_trim = max(max(0.58 * 14 * 0.72, 14 * 0.55), f_narrow + FRAME_CLEAR)
    narrow_trim = max(max(0.58 * 14 * 0.72, 5 * 0.55), f_wide + FRAME_CLEAR)
    s_narrow = net["segments"][2]
    assert abs(s_narrow["pts"][0][0]) < 1e-9
    assert abs(s_narrow["pts"][0][1] - narrow_trim) < 1e-6, \
        (s_narrow["pts"][0], narrow_trim)
    assert abs(seg_len(net["segments"][0]) - (60 - wide_trim)) < 1e-6
    assert narrow_trim > wide_trim, "the stem clears the wider frame"
    frames_disjoint(j)
    narrow_arm = [a for a in j["arms"] if a["seg_idx"] == 2][0]
    assert narrow_arm["crosswalk"] is True  # width 5 >= 5, not motorway
    print(f"test 3 (T 14/5: wide trim {wide_trim:.3f}, stem trim "
          f"{narrow_trim:.3f}) OK")

    # ---- test 4: two nodes 3 m apart are ONE compound junction --------------
    # (roads-v3 §2.6: their pads would overlap, so a pad each left a 20 cm
    #  ribbon stranded between them — 431 such pairs on the Prague tile)
    roads4 = [
        road([(0, 0), (-60, 0)]),
        road([(0, 0), (0, 60)]),
        road([(0, 0), (0, -60)]),
        road([(3, 0), (63, 0)]),
        road([(3, 0), (3, 60)]),
        road([(3, 0), (3, -60)]),
        road([(0, 0), (3, 0)]),        # the stub: 3 m, trims eat 7.7 m
        {"class": "service", "width": 4.0, "pts": [(100, 100)], "id": 9},  # degenerate
    ]
    net = build_network(roads4, StubSolve())
    check_invariants(net, roads4)
    assert len(net["junctions"]) == 1, len(net["junctions"])
    j = net["junctions"][0]
    assert j["degree"] == 8 and j["nodes"] == 2, (j["degree"], j["nodes"])
    assert abs(j["center"][0] - 1.5) < 1e-9, j["center"]  # centroid of members
    assert len(j["arms"]) == 6, len(j["arms"])
    stub = net["segments"][6]
    assert stub["internal"] is True, "the link inside the junction renders no ribbon"
    assert stub["j_start"] == stub["j_end"] == 0
    assert net["segments"][7]["internal"] is True, "1-pt road → internal"
    # (no frames_disjoint: this fixture's two north arms are PARALLEL 3 m apart,
    #  so their frames overlap by construction — there is no corner to trim
    #  against. Parallel ways are roadmerge.preprocess's job, as in test 5.)
    print(f"test 4 (two nodes 3 m apart -> 1 compound junction, degree "
          f"{j['degree']}, {len(j['arms'])} arms) OK")

    # ---- test 4a: 30 m apart stays two junctions ---------------------------
    roads4a = [road([(0, 0), (-60, 0)]), road([(0, 0), (0, 60)]),
               road([(0, 0), (0, -60)]),
               road([(30, 0), (90, 0)]), road([(30, 0), (30, 60)]),
               road([(30, 0), (30, -60)]),
               road([(0, 0), (30, 0)])]
    net4a = build_network(roads4a, StubSolve())
    check_invariants(net4a, roads4a)
    assert len(net4a["junctions"]) == 2, "well-separated nodes stay separate"
    assert not net4a["segments"][6]["internal"]
    print("test 4a (30 m apart: still two junctions with a block between) OK")

    # ---- test 4b: short block keeps a ribbon (frame surplus given back) ----
    # 26 m between two 4-way junctions: each end wants ~5.9 m of frame trim,
    # which still leaves a block — but a 14 m one must not vanish.
    def grid_block(length):
        return [
            road([(0, 0), (-60, 0)]), road([(0, 0), (0, 60)]),
            road([(0, 0), (0, -60)]),
            road([(length, 0), (length + 60, 0)]),
            road([(length, 0), (length, 60)]), road([(length, 0), (length, -60)]),
            road([(0, 0), (length, 0)]),
        ]

    # A 14 m block between two 4-way junctions cannot hold both their kerb
    # returns (7.55 m each), so the two junctions ARE one junction — which is
    # what the road looks like on the ground, and beats leaving a 20 cm ribbon
    # or a hole between two pads.
    net14 = build_network(grid_block(14.0), StubSolve())
    check_invariants(net14, grid_block(14.0))
    assert len(net14["junctions"]) == 1, len(net14["junctions"])
    assert net14["segments"][6]["internal"], "the 14 m link is inside the pad"
    for s in net14["segments"][:6]:
        assert not s["internal"], "the six legs still render"
    # 26 m holds both returns plus a real block, so it stays two junctions
    net26 = build_network(grid_block(26.0), StubSolve())
    check_invariants(net26, grid_block(26.0))
    assert len(net26["junctions"]) == 2, len(net26["junctions"])
    block = net26["segments"][6]
    assert not block["internal"] and seg_len(block) >= MIN_KEEP - 1e-6
    assert block["pts"][0][0] < block["pts"][-1][0]
    print(f"test 4b (14 m block -> one merged junction; 26 m keeps "
          f"{seg_len(block):.1f} m of ribbon between two) OK")

    # ---- test 5: cluster via alias — centroid center, cluster trim rule ----
    # nodes (0,0) and (6,0) aliased into one cluster (canonical "0,0")
    sv5 = StubSolve(alias={"12,0": "0,0"}, internal={4})
    sv5.node_z["0,0"] = 2.5
    roads5 = [
        road([(0, 0), (0, 60)]),
        road([(0, 0), (-60, 0)]),
        road([(6, 0), (66, 0)]),
        road([(6, 0), (6, 60)]),
        road([(0, 0), (6, 0)]),   # cluster-internal edge (solve.internal)
    ]
    net = build_network(roads5, sv5)
    check_invariants(net, roads5)
    assert len(net["junctions"]) == 1, "cluster collapses to one junction"
    j = net["junctions"][0]
    assert abs(j["center"][0] - 3.0) < 1e-9 and abs(j["center"][1]) < 1e-9, \
        "center = mean of member node positions"
    assert j["z"] == 2.5 and j["degree"] == 6
    assert len(j["arms"]) == 4, "internal edge contributes no arms"
    lego_cluster = 3.0 + 0.4 + 0.55 * 7   # centroid→member + pad + width share
    # cluster arms also clear each other's frames AND need kerb-return room;
    # wedges are measured from the centroid, so the centroid→member offset is
    # added back (conservative)
    cluster_trim = max(lego_cluster,
                       profile.frame_half(7, "residential") + FRAME_CLEAR + 3.0,
                       7 / 2.0 + profile.REVEAL_W
                       + RETURN_ROOM * junction_kit.RETURN_R["residential"] + 3.0)
    assert abs(net["segments"][0]["pts"][0][1] - cluster_trim) < 1e-6, \
        (net["segments"][0]["pts"][0], cluster_trim)
    assert abs(net["segments"][2]["pts"][0][0] - (6 + cluster_trim)) < 1e-6
    assert net["segments"][4]["internal"] is True
    # (no frames_disjoint here: this cluster has two PARALLEL arms 6 m apart,
    # whose frames overlap by construction — no corner exists to trim against.
    # Parallel ways are roadmerge.preprocess's job, upstream of roadnet.)
    print(f"test 5 (cluster: center (3,0), trim {cluster_trim:.2f}) OK")

    print("ALL roadnet.py self-tests passed")
