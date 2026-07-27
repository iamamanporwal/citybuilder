"""waysplit.py — cut road ways at the nodes where they actually meet.

OSM does not require a way to end at an intersection: a street is one way with
crossing streets attached at *interior* nodes. Everything downstream of here
keys junctions off way ENDPOINTS (`roadnet.build_network`), so those
intersections were invisible — no junction pad, no trim, and the side street's
carriageway *and its footpath* swept straight across the through street. On a
400 m Prague tile that was 594 intersections
(specs/roads-v3-junctions-and-surfaces.md §1.1).

This pure module splits every way at each interior node it shares with another
way **of the same network tier**, so the graph handed to `elevation.solve` and
`roadnet` has an endpoint at every real junction.

Tiers matter: a footpath T-ing into a street must NOT cut the street into two
segments with a junction pad between them — the path just stops at the kerb
(the surface authority clips it). Only comparable ways split each other:

    drive  motorway trunk primary secondary tertiary residential
           unclassified living_street service
    walk   pedestrian footway cycleway path steps track bridleway

Every part carries `parent_id` (the original OSM way id), `part` and `parts`, and
keeps the original `id` so hash-driven looks stay stable along a street; the game
export regroups parts by `parent_id`.

Coordinates: metres, X = east, Y = north. Deterministic: ways in index order,
parts in order along the way.
"""
import math

try:
    from . import geom
except ImportError:  # direct `python3 waysplit.py` execution
    import geom

DRIVE_TIER = frozenset((
    "motorway", "trunk", "primary", "secondary", "tertiary", "residential",
    "unclassified", "living_street", "service"))
WALK_TIER = frozenset((
    "pedestrian", "footway", "cycleway", "path", "steps", "track", "bridleway"))

MIN_SPLIT_GAP = 1.0   # ignore a split node this close to the previous one (m)
MIN_PART_LEN = 0.6    # never emit a part shorter than this (m)


def tier_of(cls):
    """Network tier of a road class: 'drive' | 'walk' | None (unknown)."""
    if cls in DRIVE_TIER:
        return "drive"
    if cls in WALK_TIER:
        return "walk"
    return None


def _split_indices(pts, node_ids, shared, cum):
    """Interior vertex indices to cut this way at.

    `shared` is the set of node ids that belong to >= 2 same-tier ways. Cuts
    closer than MIN_SPLIT_GAP along the way collapse into the first one, so two
    side streets 30 cm apart do not produce a dust segment between them.
    """
    out = []
    last = -1e18
    for i in range(1, len(pts) - 1):
        if node_ids[i] not in shared:
            continue
        if cum[i] - last < MIN_SPLIT_GAP:
            continue
        if cum[i] < MIN_PART_LEN or cum[-1] - cum[i] < MIN_PART_LEN:
            continue   # would leave a stub at either end
        out.append(i)
        last = cum[i]
    return out


def _part(road, pts, node_ids, index, count):
    """One split part of a road: same tags, sliced geometry, part provenance."""
    p = dict(road)
    p["pts"] = pts
    p["node_ids"] = node_ids
    p["parent_id"] = road.get("parent_id", road.get("id"))
    p["part"] = index
    p["parts"] = count
    return p


def _rotate_closed(pts, node_ids, k):
    """Rotate a closed ring so vertex k becomes its start/end (roundabouts).

    A ring has no endpoints, so nothing splits it until we cut it open at one of
    its own junction nodes — otherwise a roundabout stays a single way whose two
    ends coincide and whose side streets all attach to its interior.
    """
    n = len(pts) - 1                     # last == first
    core = pts[:-1]
    ids = node_ids[:-1]
    core = core[k:] + core[:k]
    ids = ids[k:] + ids[:k]
    return core + [core[0]], ids + [ids[0]], n


def split_roads(roads):
    """roads -> (roads2, info).

    roads2 preserves the dict shape and order (parts of one way stay adjacent
    and in order along the way). Ways that need no cut are passed through
    unchanged. info: {"ways_split", "parts_added", "cut_nodes",
    "skipped_misaligned"}.
    """
    # ---- 1. node -> same-tier ways referencing it --------------------------
    refs = {}      # node id -> {tier: set(way index)}
    for i, r in enumerate(roads):
        pts = r.get("pts") or []
        nids = r.get("node_ids") or []
        tier = tier_of(r.get("class"))
        if tier is None or len(pts) < 2 or len(nids) != len(pts):
            continue
        for nid in set(nids):
            refs.setdefault(nid, {}).setdefault(tier, set()).add(i)

    shared_by_tier = {
        "drive": {n for n, t in refs.items() if len(t.get("drive", ())) >= 2},
        "walk": {n for n, t in refs.items() if len(t.get("walk", ())) >= 2},
    }
    # a walk way also ends cleanly where two drive ways meet it, but it must not
    # cut a drive way: the sets stay separate on purpose.

    out = []
    info = {"ways_split": 0, "parts_added": 0, "cut_nodes": 0,
            "skipped_misaligned": 0}
    for r in roads:
        pts = [(float(p[0]), float(p[1])) for p in (r.get("pts") or [])]
        nids = list(r.get("node_ids") or [])
        tier = tier_of(r.get("class"))
        if len(pts) < 2 or tier is None:
            out.append(r)
            continue
        if len(nids) != len(pts):
            info["skipped_misaligned"] += 1
            out.append(r)
            continue
        shared = shared_by_tier[tier]
        closed = nids[0] == nids[-1] and len(pts) > 3
        if closed:
            # cut the ring open at its first shared node, then treat normally
            k = next((i for i in range(1, len(pts) - 1) if nids[i] in shared),
                     None)
            if k is None:
                out.append(r)
                continue
            pts, nids, _n = _rotate_closed(pts, nids, k)
        cum = geom.arc_lengths(pts)
        cuts = _split_indices(pts, nids, shared, cum)
        if closed:
            # the ring is now open at k: the seam itself is a junction node, and
            # the remaining shared nodes cut it into arcs
            pass
        if not cuts:
            out.append(r)
            continue
        bounds = [0] + cuts + [len(pts) - 1]
        parts = []
        for a, b in zip(bounds, bounds[1:]):
            seg = pts[a:b + 1]
            if len(seg) < 2 or geom.arc_lengths(seg)[-1] < MIN_PART_LEN:
                continue
            parts.append((seg, nids[a:b + 1]))
        if len(parts) < 2:
            out.append(r)
            continue
        for k, (seg, sids) in enumerate(parts):
            out.append(_part(r, seg, sids, k, len(parts)))
        info["ways_split"] += 1
        info["parts_added"] += len(parts) - 1
        info["cut_nodes"] += len(cuts)
    return out, info


# ============================================================================
# Self-tests — python3 waysplit.py (no bpy)
# ============================================================================
if __name__ == "__main__":
    def road(rid, pts, nids, cls="residential", **kw):
        r = {"id": rid, "class": cls, "width": 7.0, "pts": pts,
             "node_ids": nids, "oneway": False, "bridge": False, "layer": 0}
        r.update(kw)
        return r

    def length(r):
        return geom.arc_lengths(r["pts"])[-1]

    def check_invariants(roads2, roads):
        """Geometry is conserved: same total length per parent, endpoints kept,
        node_ids stay aligned with pts, parts are contiguous and in order."""
        by_parent = {}
        for r in roads2:
            assert len(r["node_ids"]) == len(r["pts"]), "node_ids/pts aligned"
            by_parent.setdefault(r.get("parent_id", r["id"]), []).append(r)
        for src in roads:
            fam = by_parent[src.get("parent_id", src["id"])]
            total = sum(length(p) for p in fam)
            assert abs(total - geom.arc_lengths(src["pts"])[-1]) < 1e-6, \
                (src["id"], total)
            fam_sorted = sorted(fam, key=lambda p: p.get("part", 0))
            assert fam_sorted == fam, "parts stay in order along the way"
            for a, b in zip(fam, fam[1:]):
                assert a["pts"][-1] == b["pts"][0], "parts share the cut point"
                assert a["node_ids"][-1] == b["node_ids"][0]
            if len(fam) > 1:
                assert fam[0]["pts"][0] == src["pts"][0]
                assert fam[-1]["pts"][-1] == src["pts"][-1]
                assert {p["parts"] for p in fam} == {len(fam)}

    # ---- 1. the T that used to be invisible ---------------------------------
    # a 120 m avenue with a side street ending on its middle node (id 3)
    avenue = road(1, [(0, 0), (60, 0), (120, 0)], [2, 3, 4])
    side = road(2, [(60, 0), (60, 60)], [3, 5])
    roads2, info = split_roads([avenue, side])
    check_invariants(roads2, [avenue, side])
    assert info["ways_split"] == 1 and info["parts_added"] == 1
    assert len(roads2) == 3
    a0, a1, sd = roads2
    assert a0["pts"] == [(0.0, 0.0), (60.0, 0.0)] and a0["part"] == 0
    assert a1["pts"] == [(60.0, 0.0), (120.0, 0.0)] and a1["part"] == 1
    assert a0["parent_id"] == 1 and a1["parent_id"] == 1 and a0["id"] == 1
    assert sd is side, "the stem needed no cut — passed through unchanged"
    print(f"test 1 (T at an interior node: 1 way -> {a1['parts']} parts) OK")

    # ---- 2. X crossing: both ways pass through ------------------------------
    ew = road(1, [(-50, 0), (0, 0), (50, 0)], [1, 9, 2])
    ns = road(2, [(0, -50), (0, 0), (0, 50)], [3, 9, 4])
    roads2, info = split_roads([ew, ns])
    check_invariants(roads2, [ew, ns])
    assert len(roads2) == 4 and info["ways_split"] == 2
    assert all(r["parts"] == 2 for r in roads2)
    ends = sorted(tuple(r["pts"][0]) for r in roads2)
    assert ends == [(-50.0, 0.0), (0.0, -50.0), (0.0, 0.0), (0.0, 0.0)], ends
    print("test 2 (X crossing: both ways cut at the shared node) OK")

    # ---- 3. tiers: a footpath must not cut the street -----------------------
    street = road(1, [(0, 0), (60, 0), (120, 0)], [2, 3, 4])
    path = road(2, [(60, 0), (60, 40)], [3, 7], cls="footway", width=2.0)
    roads2, info = split_roads([street, path])
    assert info["ways_split"] == 0 and len(roads2) == 2, \
        "a walk-tier way may not split a drive-tier way"
    # ... but two footpaths do split each other
    p1 = road(3, [(0, 0), (30, 0), (60, 0)], [10, 11, 12], cls="footway", width=2.0)
    p2 = road(4, [(30, 0), (30, 30)], [11, 13], cls="footway", width=2.0)
    roads2, info = split_roads([p1, p2])
    assert info["ways_split"] == 1 and len(roads2) == 3
    print("test 3 (tier policy: paths don't shred streets, paths split paths) OK")

    # ---- 4. multiple cuts on one way, order preserved -----------------------
    long_way = road(1, [(x * 1.0, 0.0) for x in range(0, 121, 10)],
                    list(range(100, 113)))
    stubs = [road(10 + k, [(x, 0), (x, 30)], [100 + k, 900 + k])
             for k, x in ((3, 30.0), (6, 60.0), (9, 90.0))]
    roads2, info = split_roads([long_way] + stubs)
    check_invariants(roads2, [long_way] + stubs)
    fam = [r for r in roads2 if r.get("parent_id") == 1]
    assert len(fam) == 4, len(fam)
    assert [round(length(p)) for p in fam] == [30, 30, 30, 30]
    assert [p["part"] for p in fam] == [0, 1, 2, 3]
    print(f"test 4 (three side streets -> {len(fam)} parts, lengths conserved) OK")

    # ---- 5. dust guard: two cuts 30 cm apart collapse to one ---------------
    host = road(1, [(0, 0), (20, 0), (20.3, 0), (60, 0)], [1, 2, 3, 4])
    s1 = road(2, [(20, 0), (20, 30)], [2, 8])
    s2 = road(3, [(20.3, 0), (20.3, -30)], [3, 9])
    roads2, info = split_roads([host, s1, s2])
    check_invariants(roads2, [host, s1, s2])
    fam = [r for r in roads2 if r.get("parent_id") == 1]
    assert len(fam) == 2, [length(p) for p in fam]
    assert info["cut_nodes"] == 1
    print("test 5 (cuts closer than 1 m collapse - no dust segments) OK")

    # ---- 6. stub guard: a shared node 20 cm from the end is not a cut -------
    host = road(1, [(0, 0), (0.2, 0), (60, 0)], [1, 2, 3])
    s1 = road(2, [(0.2, 0), (0.2, 30)], [2, 8])
    roads2, info = split_roads([host, s1])
    assert info["ways_split"] == 0, "cut would leave a 0.2 m stub"
    print("test 6 (no cut that would leave a sub-0.6 m stub) OK")

    # ---- 7. closed ring (roundabout) is opened at a junction node ----------
    n = 12
    ring_pts = [(20.0 * math.cos(2 * math.pi * k / n),
                 20.0 * math.sin(2 * math.pi * k / n)) for k in range(n)]
    ring_pts.append(ring_pts[0])
    ring_ids = list(range(50, 50 + n)) + [50]
    ring = road(1, ring_pts, ring_ids, cls="tertiary",
                junction_tag="roundabout", roundabout=True)
    legs = [road(20 + k, [ring_pts[k], (ring_pts[k][0] * 4, ring_pts[k][1] * 4)],
                 [50 + k, 700 + k])
            for k in (0, 3, 6, 9)]
    roads2, info = split_roads([ring] + legs)
    fam = [r for r in roads2 if r.get("parent_id") == 1]
    assert len(fam) == 4, len(fam)
    assert all(r.get("roundabout") for r in fam), "tags survive the split"
    total = sum(length(p) for p in fam)
    assert abs(total - geom.arc_lengths(ring_pts)[-1]) < 1e-6, total
    # every arc runs between two leg nodes
    leg_nodes = {50, 53, 56, 59}
    for p in fam:
        assert p["node_ids"][0] in leg_nodes and p["node_ids"][-1] in leg_nodes
    print(f"test 7 (roundabout ring -> {len(fam)} arcs between its legs) OK")

    # ---- 8. degenerate / misaligned input passes through -------------------
    bad = [road(1, [(0, 0)], [1]),                       # single point
           road(2, [(0, 0), (10, 0)], [1, 2, 3]),        # misaligned ids
           {"id": 3, "class": "raceway", "pts": [(0, 0), (5, 0)],
            "node_ids": [4, 5], "width": 5.0}]           # unknown tier
    roads2, info = split_roads(bad)
    assert len(roads2) == 3 and info["skipped_misaligned"] == 1
    assert all(a is b for a, b in zip(roads2, bad)), "untouched objects"
    print("test 8 (degenerate input passes through untouched) OK")

    # ---- 9. determinism -----------------------------------------------------
    base = [long_way] + stubs
    r1, i1 = split_roads([dict(r) for r in base])
    r2, i2 = split_roads([dict(r) for r in base])
    assert i1 == i2 and [r["pts"] for r in r1] == [r["pts"] for r in r2]
    print("test 9 (deterministic) OK")

    print("ALL waysplit.py self-tests passed")
