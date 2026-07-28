"""Parallel-way merge pre-pass (osm2streets-inspired, PLAN.md §3.2 step 1).

OSM maps one physical street as several ways: dual carriageways are two
opposite oneways, protected cycle tracks and sidewalks are separate parallel
ways. Swept independently they overlap or leave slivers (the Cable Street
bug). This pure module rewrites graph["roads"] BEFORE the elevation solve:

- **Sidepath absorption**: a cycleway/footway running parallel to a drivable
  road is removed; cycleways annotate the host with
  `sidepaths: [{"side": +1|-1, "kind", "width"}]` (profile.py renders a cycle
  band inside the frame), footways just vanish (the framed sidewalk already
  provides the walk).
- **Dual-carriageway clamp**: paired opposite oneways get their widths clamped
  so the inner edges stop short of the shared median, and `median_side` marks
  the inner side (profile.py renders curb-only there, no sidewalk into the
  median).

Detection (PLAN §5.2): sampled every SAMPLE_STEP m; a pair matches when
bearing aligns within BEARING_TOL, the gap is inside the class-dependent
bound, and coverage ≥ COVERAGE.
"""
import math

try:
    from . import geom, profile
except ImportError:
    import geom
    import profile

SAMPLE_STEP = 10.0     # m between probe stations along the candidate way
COVERAGE = 0.6         # fraction of stations that must match the same host
SIDEWALK_COVERAGE = 0.45  # ... relaxed for ways OSM already tags as pavements
BEARING_TOL_DEG = 20.0 # |angle between ways| tolerance
BEARING_TOL_WALK = 45.0  # ... looser for tagged pavements: they bend at corners
SIDE_CONSIST = 0.8     # fraction of matching stations on the majority side
SIDEPATH_EXTRA = 6.0   # max verge gap between host edge and sidepath edge (m)
SIDEWALK_SLACK = 1.5   # a tagged pavement inside host frame + this = duplicate
BURIED_COVERAGE = 0.98    # a way this fully inside street frames is buried in them
DUAL_GAP_FACTOR = 0.8  # dual match when centreline gap < (wA+wB) * this
MEDIAN_CLEAR = 0.3     # each clamped edge stops this short of the median (m)
MIN_CARRIAGEWAY = 4.5  # never clamp a carriageway narrower than this (m)
MIN_STATIONS = 3       # a candidate needs this many probes to vote
STATION_MIN_STEP = 1.5 # ... so short ways sample finer instead of being skipped

_PATH_CLASSES = {"cycleway", "footway"}
# Classes that can HOST a sidepath. `pedestrian` is frameless but is still a
# paved surface, and in an old town it is the host of hundreds of separately
# mapped pavements — leaving it out was half the missed recall.
_HOST_EXCLUDED = {"footway", "cycleway"}
_COS_TOL = math.cos(math.radians(BEARING_TOL_DEG))
_COS_TOL_WALK = math.cos(math.radians(BEARING_TOL_WALK))


def _stations(pts, step=SAMPLE_STEP):
    """(point, unit direction) samples along a polyline, ~step m apart.

    The step shrinks (to STATION_MIN_STEP) on short ways so they still produce
    MIN_STATIONS probes. With a fixed 10 m step every pavement shorter than
    ~20 m produced 2 stations and was silently never matched — and OSM splits
    pavements at every crossing, so that was most of them.
    """
    cum = geom.arc_lengths(pts)
    total = cum[-1]
    if total < 1e-6:
        return []
    step = max(STATION_MIN_STEP, min(step, total / (MIN_STATIONS - 1)))
    # a 2 m kerb-corner connector is still a pavement: never sample it with
    # fewer than MIN_STATIONS probes just because it is short
    n = max(MIN_STATIONS, int(total / step) + 1)
    out = []
    j = 1
    for k in range(n):
        s = total * k / (n - 1)
        while j < len(cum) - 1 and cum[j] < s:
            j += 1
        span = cum[j] - cum[j - 1]
        t = 0.0 if span <= 0 else (s - cum[j - 1]) / span
        x = pts[j - 1][0] + (pts[j][0] - pts[j - 1][0]) * t
        y = pts[j - 1][1] + (pts[j][1] - pts[j - 1][1]) * t
        dx, dy = pts[j][0] - pts[j - 1][0], pts[j][1] - pts[j - 1][1]
        ln = math.hypot(dx, dy) or 1.0
        out.append(((x, y), (dx / ln, dy / ln)))
    return out


def _build_index(roads, idxs):
    grid = geom.SpatialGrid(cell=32.0)
    for ri in idxs:
        pts = roads[ri].get("pts") or []
        for i in range(len(pts) - 1):
            grid.insert_segment(pts[i], pts[i + 1],
                                (ri, pts[i], pts[i + 1]), pad=30.0)
    return grid


def _nearest_on(grid, p, exclude_ri):
    """Nearest indexed segment to p: (road_idx, dist, seg direction, side).

    side = +1 when p lies LEFT of the segment's travel direction.
    """
    best = None
    for (ri, a, b) in grid.query(p[0], p[1], pad=30.0):
        if ri == exclude_ri:
            continue
        dist, _close, _t = geom.seg_point_dist(p, a, b)
        if best is None or dist < best[1]:
            dx, dy = b[0] - a[0], b[1] - a[1]
            ln = math.hypot(dx, dy) or 1.0
            d = (dx / ln, dy / ln)
            cross = d[0] * (p[1] - a[1]) - d[1] * (p[0] - a[0])
            best = (ri, dist, d, 1 if cross >= 0 else -1)
    return best


def _match(roads, src_ri, grid, gap_fn, anti_parallel=False, coverage=COVERAGE,
           any_host=False, cos_tol=_COS_TOL):
    """Probe src road against the index. Returns (host_ri, side, mean_gap)
    when one host matches with enough coverage and side consistency.

    `any_host` pools coverage across ALL matched hosts instead of requiring one
    host to carry it, and drops the side-consistency test. That is the rule for
    a way OSM already tags as a pavement: OSM splits pavements at every
    crossing, so a piece routinely wraps a corner and belongs to *two* streets —
    both of which draw their own pavement, so either way it is a duplicate. With
    the single-host rule those corner pieces stayed and were 857 of the
    remaining overlap samples.
    """
    src = roads[src_ri]
    stations = _stations(src["pts"])
    if len(stations) < MIN_STATIONS:
        return None
    votes = {}
    for p, d in stations:
        hit = _nearest_on(grid, p, src_ri)
        if hit is None:
            continue
        ri, dist, hd, side = hit
        dot = d[0] * hd[0] + d[1] * hd[1]
        aligned = (-dot if anti_parallel else abs(dot)) > cos_tol
        if not aligned or dist > gap_fn(src, roads[ri]):
            continue
        rec = votes.setdefault(ri, {"n": 0, "gap": 0.0, "sides": 0})
        rec["n"] += 1
        rec["gap"] += dist
        rec["sides"] += side
    if not votes:
        return None
    host_ri, rec = max(votes.items(), key=lambda kv: kv[1]["n"])
    matched = sum(v["n"] for v in votes.values()) if any_host else rec["n"]
    if matched / len(stations) < coverage:
        return None
    if not any_host and abs(rec["sides"]) / rec["n"] < SIDE_CONSIST * 2 - 1:
        return None
    # side of the HOST that the src runs along: src left-of-host => host's left
    host_side = 1 if rec["sides"] >= 0 else -1
    return host_ri, host_side, rec["gap"] / rec["n"]


def _level(r):
    """Effective vertical level of a way, for deciding what may merge into what.

    Mirrors elevation.py's own rule (`max(layer, 1) * BRIDGE_LAYER_H`): a way
    tagged bridge=yes with no layer tag still sits one deck up. Without that,
    a deck pavement tagged bridge=yes/layer=(absent) would read as level 0 and
    never merge into its own carriageway at layer 1.
    """
    lv = int(r.get("layer") or 0)
    return max(lv, 1) if r.get("bridge") else lv


def preprocess(roads):
    """roads -> (roads2, info). roads2 preserves dict shape; absorbed sidepaths
    removed, hosts annotated with `sidepaths`, dual halves annotated with
    `median_side` + clamped `width`. Deterministic, id-order stable."""
    drivable = [i for i, r in enumerate(roads)
                if r["class"] not in _PATH_CLASSES and r["class"] != "pedestrian"
                and not r.get("tunnel") and len(r.get("pts") or []) >= 2]
    # sidepath hosts additionally include pedestrian streets (see _HOST_EXCLUDED)
    hosts = [i for i, r in enumerate(roads)
             if r["class"] not in _HOST_EXCLUDED and not r.get("tunnel")
             and len(r.get("pts") or []) >= 2]
    grid = _build_index(roads, drivable)
    host_grid = _build_index(roads, hosts)
    info = {"absorbed": {}, "duals": []}

    # ---- pass 1: dual carriageways (opposite oneways, same class or name) ----
    seen_pairs = set()
    for ai in drivable:
        a = roads[ai]
        if not a.get("oneway") or a.get("bridge"):
            continue
        m = _match(roads, ai, grid,
                   lambda s, h: (s["width"] + h["width"]) * DUAL_GAP_FACTOR,
                   anti_parallel=True)
        if not m:
            continue
        bi, side, gap = m
        b = roads[bi]
        if not b.get("oneway") or b.get("bridge"):
            continue
        if not (a["class"] == b["class"]
                or (a.get("name") and a.get("name") == b.get("name"))):
            continue
        pair = (min(ai, bi), max(ai, bi))
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        # clamp both halves so inner edges stop MEDIAN_CLEAR short of the median
        for ri, s in ((ai, side), (bi, -side if side else -1)):
            r = roads[ri]
            new_w = max(MIN_CARRIAGEWAY, min(r["width"], gap - 2 * MEDIAN_CLEAR))
            r["width"] = new_w
            r["median_side"] = s
        # the OTHER half's side: recompute properly from its own perspective
        mb = _match(roads, bi, grid,
                    lambda s, h: (s["width"] + h["width"]) * DUAL_GAP_FACTOR,
                    anti_parallel=True)
        if mb and mb[0] == ai:
            roads[bi]["median_side"] = mb[1]
        info["duals"].append({"a": a["id"], "b": b["id"],
                              "gap": round(gap, 2), "width": roads[ai]["width"]})

    # ---- pass 2: sidepath absorption (after clamping, edges are honest) ----
    # Two bounds, because the two cases mean different things:
    #   * an untagged path parallel to a street may be a genuinely separate
    #     route, so it must run close (host edge + SIDEPATH_EXTRA) to be absorbed;
    #   * a way OSM tags `footway=sidewalk` IS that street's pavement by
    #     definition, so anything inside the host's finished frame plus a little
    #     slack is a duplicate of the sidewalk we already build.
    def _gap_generic(s, h):
        return h["width"] / 2 + s["width"] / 2 + SIDEPATH_EXTRA

    def _host_frame(h):
        return profile.frame_half(h.get("width"), h.get("class"),
                                  h.get("surface"), framed=True,
                                  bridge=h.get("bridge"), at_junction=False)

    def _gap_sidewalk(s, h):
        bound = _host_frame(h) + SIDEWALK_SLACK
        if h.get("bridge"):
            # a bridge's frame_half is the bare carriageway (no verge/footpath
            # bands), so a deck pavement sits well outside it — fall back to the
            # generic edge-to-edge bound or it can never be matched
            bound = max(bound, _gap_generic(s, h))
        return bound

    def _gap_inside_frame(s, h):
        return _host_frame(h)

    removed = set()
    for pi, p in enumerate(roads):
        if p.get("tunnel"):
            continue
        # Bridge pavements ARE absorbable (a deck's footways are usually tagged
        # as their own parallel bridge ways, and left alone each one builds its
        # own deck + parapets alongside the carriageway's — three walls where
        # the bridge has two). The level guard below is what makes this safe.
        tagged_walk = p.get("path_kind") == "sidewalk"
        if p["class"] not in _PATH_CLASSES and not tagged_walk:
            continue
        if tagged_walk:
            m = _match(roads, pi, host_grid, _gap_sidewalk,
                       coverage=SIDEWALK_COVERAGE, any_host=True,
                       cos_tol=_COS_TOL_WALK)
        else:
            m = _match(roads, pi, grid, _gap_generic)
            if not m:
                # Untagged, but geometrically a duplicate: most of its length
                # runs INSIDE a street's finished cross-section, i.e. it is
                # drawn on the pavement that street already builds. Two
                # surfaces on the same ground is the flicker, so the street
                # wins. The bearing test (45 deg) keeps genuine crossing paths.
                m = _match(roads, pi, host_grid, _gap_inside_frame,
                           coverage=COVERAGE, any_host=True,
                           cos_tol=_COS_TOL_WALK)
        if not m:
            # Last rule, and the one that catches kerb links: a way whose WHOLE
            # length lies inside street frames is buried in pavement those
            # streets already build, whatever its bearing. A way that genuinely
            # crosses a street sticks out past both frames and so never
            # qualifies — which is why no bearing test is needed here.
            m = _match(roads, pi, host_grid, _gap_inside_frame,
                       coverage=BURIED_COVERAGE, any_host=True, cos_tol=-1.0)
        if not m:
            continue
        host_ri, side, gap = m
        host = roads[host_ri]
        # Level guard: only merge a path into a host at the SAME level. In plan
        # view a footbridge sits right on top of the street it crosses, so
        # without this a span would be absorbed into the road underneath it and
        # vanish — and a ground pavement would be absorbed into a deck above it.
        if (bool(p.get("bridge")) != bool(host.get("bridge"))
                or _level(p) != _level(host)):
            continue
        # don't absorb into the median side of a dual (track runs outside)
        if host.get("median_side") == side:
            continue
        removed.add(pi)
        info["absorbed"][p["id"]] = host["id"]
        if p["class"] == "cycleway" and not tagged_walk:
            host.setdefault("sidepaths", []).append(
                {"side": side, "kind": "cycleway",
                 "width": max(1.5, min(3.5, p["width"]))})
        elif host.get("bridge"):
            # A street host needs no annotation: its framed cross-section builds
            # a pavement anyway, so the absorbed way was pure duplication. A
            # BRIDGE host has no framed-side branch, so record the walkway or
            # the deck silently loses it (profile._bridge_extras builds it).
            host.setdefault("sidepaths", []).append(
                {"side": side, "kind": "footway",
                 "width": max(1.5, min(4.0, p["width"]))})

    roads2 = [r for i, r in enumerate(roads) if i not in removed]
    info["removed"] = len(removed)
    return roads2, info


# ---- self-tests -----------------------------------------------------------------

if __name__ == "__main__":
    def road(id, pts, cls="secondary", width=9.0, oneway=False, name=None,
             path_kind=None):
        return {"id": id, "class": cls, "width": width, "lanes": 2,
                "oneway": oneway, "roundabout": False, "pts": pts,
                "node_ids": [], "bridge": False, "tunnel": False, "layer": 0,
                "name": name, "surface": None, "structure": None,
                "wikidata": None, "maxspeed": None, "elev": None,
                "path_kind": path_kind}

    # 1. cycleway parallel on the left (+y) of a secondary → absorbed w/ band
    roads = [
        road(1, [(0, 0), (200, 0)]),
        road(2, [(0, 7), (200, 7)], cls="cycleway", width=3.0),
    ]
    r2, info = preprocess(roads)
    assert len(r2) == 1 and info["absorbed"] == {2: 1}, info
    sp = r2[0].get("sidepaths")
    assert sp and sp[0]["side"] == 1 and sp[0]["kind"] == "cycleway", sp
    print("test 1 OK (cycleway absorbed, left side)")

    # 2. footway absorbed silently (no band); far footway kept
    roads = [
        road(1, [(0, 0), (200, 0)]),
        road(2, [(200, -6), (0, -6)], cls="footway", width=2.0),
        road(3, [(0, 40), (200, 40)], cls="footway", width=2.0),
    ]
    r2, info = preprocess(roads)
    ids = {r["id"] for r in r2}
    assert ids == {1, 3} and not r2[0].get("sidepaths"), (ids, r2[0])
    print("test 2 OK (footway absorbed, distant one kept)")

    # 3. dual carriageway: opposite oneways 8 m apart, widths 9 → clamped
    roads = [
        road(1, [(0, 0), (300, 0)], oneway=True, name="Cable Street"),
        road(2, [(300, 8), (0, 8)], oneway=True, name="Cable Street"),
    ]
    r2, info = preprocess(roads)
    assert len(info["duals"]) == 1, info
    wa, wb = r2[0]["width"], r2[1]["width"]
    assert abs(wa - 7.4) < 0.05 and abs(wb - 7.4) < 0.05, (wa, wb)
    # inner edges: a top edge at w/2=3.7 < 8-3.7=4.3 → no overlap, 0.6 m median
    assert r2[0]["median_side"] == 1 and r2[1]["median_side"] == 1, \
        (r2[0]["median_side"], r2[1]["median_side"])
    print(f"test 3 OK (dual clamped to {wa:.2f} m, median sides set)")

    # 4. perpendicular road untouched; diverging diagonal kept; a SHORT track
    #    fully alongside the host is legitimately absorbed (coverage is
    #    measured along the candidate path)
    roads = [
        road(1, [(0, 0), (200, 0)]),
        road(2, [(100, -100), (100, 100)]),                    # crosses at 90°
        road(3, [(0, 6), (150, 80)], cls="cycleway", width=2),  # bearing ~26°
        road(4, [(50, 6), (90, 6)], cls="cycleway", width=2),   # short, parallel
    ]
    r2, info = preprocess(roads)
    ids = {r["id"] for r in r2}
    assert ids == {1, 2, 3} and info["absorbed"] == {4: 1} and not info["duals"], \
        (ids, info)
    print("test 4 OK (perpendicular/diagonal untouched, short parallel absorbed)")

    # 5. deterministic
    roads_a = [road(1, [(0, 0), (200, 0)]),
               road(2, [(0, 7), (200, 7)], cls="cycleway", width=3.0)]
    roads_b = [road(1, [(0, 0), (200, 0)]),
               road(2, [(0, 7), (200, 7)], cls="cycleway", width=3.0)]
    assert preprocess(roads_a)[0] == preprocess(roads_b)[0]
    print("test 5 OK (deterministic)")

    # ---- roads-v3 §2.6 recall: tagged pavements, short ways, ped hosts -----
    # 6. a 12 m `footway=sidewalk` stub: too short to produce 3 stations at the
    #    old fixed 10 m step, so it was never even probed. Now absorbed.
    roads = [road(1, [(0, 0), (200, 0)], cls="residential", width=7.0),
             road(2, [(20, 5.2), (32, 5.2)], cls="footway", width=2.0,
                  path_kind="sidewalk")]
    r2, info = preprocess(roads)
    assert info["absorbed"] == {2: 1}, info
    assert len(_stations([(20, 5.2), (32, 5.2)])) >= MIN_STATIONS
    print("test 6 OK (12 m tagged pavement absorbed - short-way sampling)")

    # 7. pedestrian streets can host a pavement (old-town case)
    roads = [road(1, [(0, 0), (120, 0)], cls="pedestrian", width=5.0),
             road(2, [(0, 3.4), (120, 3.4)], cls="footway", width=2.0,
                  path_kind="sidewalk")]
    r2, info = preprocess(roads)
    assert info["absorbed"] == {2: 1}, info
    print("test 7 OK (pedestrian street hosts its own pavement)")

    # 8. a pavement 12 m out is NOT this street's pavement (frame + slack bound)
    roads = [road(1, [(0, 0), (200, 0)], cls="residential", width=7.0),
             road(2, [(0, 12.0), (200, 12.0)], cls="footway", width=2.0,
                  path_kind="sidewalk")]
    r2, info = preprocess(roads)
    assert info["absorbed"] == {}, info
    assert len(r2) == 2
    print("test 8 OK (far pavement kept - frame-relative gap bound)")

    # 9. untagged footways keep the stricter generic bound
    roads = [road(1, [(0, 0), (200, 0)], cls="residential", width=7.0),
             road(2, [(0, 9.0), (200, 9.0)], cls="footway", width=2.0)]
    r2, info = preprocess(roads)
    assert info["absorbed"] == {2: 1}, "within host edge + 6 m"
    print("test 9 OK (untagged path still uses the generic bound)")

    # 10. a bridge deck's own pavements ARE absorbed, and are recorded as
    # sidepaths so profile._bridge_extras can build them: a bridge has no
    # framed-side branch, so an unrecorded walkway would simply vanish.
    # (Left alone they instead build a second deck + parapets alongside the
    # carriageway's — the "three walls on a two-walled bridge" defect.)
    span = [(x * 8.0, 0.0) for x in range(25)]        # 192 m
    for layer, kind in ((1, "sidewalk"), (0, None)):  # layer often untagged
        roads = [road(1, span, cls="residential", width=9.0, name="most"),
                 road(2, [(p[0], 7.0) for p in span], cls="footway",
                      width=3.0, path_kind=kind),
                 road(3, [(p[0], -7.0) for p in span], cls="footway",
                      width=3.0, path_kind=kind)]
        for r in roads:
            r["bridge"], r["layer"] = True, layer
        r2, info = preprocess(roads)
        assert info["absorbed"] == {2: 1, 3: 1}, (layer, kind, info)
        sp = r2[0].get("sidepaths") or []
        assert {s["side"] for s in sp} == {1, -1}, sp
        assert all(s["kind"] == "footway" and s["width"] == 3.0 for s in sp), sp
    # ...but a footway at ground level must NEVER merge into the deck above it
    roads = [road(1, span, cls="residential", width=9.0, name="most"),
             road(2, [(p[0], 7.0) for p in span], cls="footway", width=3.0,
                  path_kind="sidewalk")]
    roads[0]["bridge"], roads[0]["layer"] = True, 1
    r2, info = preprocess(roads)
    assert info["absorbed"] == {}, f"cross-level merge must be refused: {info}"
    print("test 10 OK (deck pavements absorbed as sidepaths; cross-level refused)")
    print("ALL roadmerge self-tests passed")