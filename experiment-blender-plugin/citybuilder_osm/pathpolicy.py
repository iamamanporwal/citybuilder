"""pathpolicy.py — decide who owns each piece of pedestrian infrastructure.

OSM maps pedestrian infrastructure as separate ways laid over the carriageway it
belongs to. On a 400 m Prague tile, 76 % of the ways we swept as "roads" were
pedestrian, and two sub-kinds were pure damage
(specs/roads-v3-junctions-and-surfaces.md §1.1):

  * `footway=crossing` (119 ways) — a way ACROSS the carriageway. Swept as a
    2 m ribbon it is the cross of pavement lying over the asphalt, plus two
    coplanar surfaces fighting for the same pixels. A crossing is **paint on
    the junction**, not a road: it becomes a crossing record the junction kit
    consumes.
  * `footway=sidewalk` (299 ways) — a way ALONGSIDE the carriageway, i.e. the
    pavement the framed cross-section already draws. Two sidewalks at slightly
    different heights is the staircase kerb in the driver view. Absorbed by
    `roadmerge` when a host street is found; kept only when it is orphaned
    (host outside the scene), where it is the only pavement there is.

  * `footway=traffic_island` / `access_aisle` — refuge islands and parking
    aisles. The junction kit draws islands as raised geometry; aisles are
    markings on a car park, never a path. Both are dropped.

This module is the *tag-driven* half of that decision (cheap, exact). The
*geometric* half — is there really a host street beside this pavement — stays in
`roadmerge.preprocess`, which already samples parallel ways.

Pure module (stdlib + geom). Deterministic: input order preserved.
"""
import math

try:
    from . import geom
except ImportError:  # direct `python3 pathpolicy.py` execution
    import geom

# sub-kinds that never render as a ribbon
DROP_KINDS = frozenset(("traffic_island", "access_aisle"))
CROSSING_KIND = "crossing"
SIDEWALK_KIND = "sidewalk"

CROSSING_MAX_LEN = 40.0   # a "crossing" longer than this is a real path, not a
                          # crossing (mis-tagged park route)
CROSSING_MIN_LEN = 0.8    # ... and shorter than this is noise
DEFAULT_CROSSING_W = 3.0  # zebra depth when the way carries no width (m)


def _length(pts):
    return geom.arc_lengths(pts)[-1] if len(pts) >= 2 else 0.0


def crossing_record(road):
    """A crossing way -> the record the junction kit paints from.

    `axis` is the unit direction the pedestrians walk (i.e. ACROSS the road), so
    the kit can match the crossing to the leg it belongs to by testing the axis
    against the leg's own direction.
    """
    pts = [(float(p[0]), float(p[1])) for p in road["pts"]]
    ax = pts[-1][0] - pts[0][0]
    ay = pts[-1][1] - pts[0][1]
    ln = math.hypot(ax, ay) or 1.0
    mid = _length(pts) / 2.0
    cum = geom.arc_lengths(pts)
    cx, cy = pts[-1]
    for i in range(1, len(cum)):        # midpoint along the walked line
        if cum[i] >= mid:
            t = (mid - cum[i - 1]) / max(1e-9, cum[i] - cum[i - 1])
            cx = geom.lerp(pts[i - 1][0], pts[i][0], t)
            cy = geom.lerp(pts[i - 1][1], pts[i][1], t)
            break
    return {
        "id": road.get("id"),
        "pts": pts,
        "center": (cx, cy),
        "axis": (ax / ln, ay / ln),
        "span": _length(pts),
        "style": road.get("crossing_style") or "zebra",
        "width": max(2.0, min(6.0, float(road.get("width") or DEFAULT_CROSSING_W))),
        "cls": road.get("class"),
    }


def apply(roads):
    """roads -> (roads2, crossings, info).

    roads2 keeps input order minus the ways this policy removes. `crossings` is
    the list of crossing records for the junction kit. info counts each bucket
    so the build log and diag tool can show what happened.
    """
    out, crossings = [], []
    info = {"crossings": 0, "dropped_islands": 0, "kept_long_crossings": 0,
            "sidewalk_ways": 0}
    for r in roads:
        kind = r.get("path_kind")
        pts = r.get("pts") or []
        if kind == SIDEWALK_KIND:
            info["sidewalk_ways"] += 1        # roadmerge decides; keep for now
            out.append(r)
            continue
        if kind in DROP_KINDS:
            info["dropped_islands"] += 1
            continue
        if kind == CROSSING_KIND and len(pts) >= 2:
            ln = _length(pts)
            if CROSSING_MIN_LEN <= ln <= CROSSING_MAX_LEN:
                crossings.append(crossing_record(r))
                info["crossings"] += 1
                continue
            info["kept_long_crossings"] += 1
        out.append(r)
    return out, crossings, info


def mark_sidewalks(roads, absorbed_ids):
    """After roadmerge has absorbed what it could, report the orphans.

    A `footway=sidewalk` way that no host claimed is kept (it is the only
    pavement in that spot) but flagged `orphan_sidewalk` so the surface
    authority can give it lower priority than a real carriageway.
    """
    n_orphan = 0
    for r in roads:
        if r.get("path_kind") != SIDEWALK_KIND:
            continue
        if r.get("id") in absorbed_ids:
            continue
        r["orphan_sidewalk"] = True
        n_orphan += 1
    return n_orphan


# ============================================================================
# Self-tests — python3 pathpolicy.py (no bpy)
# ============================================================================
if __name__ == "__main__":
    def road(rid, pts, cls="footway", kind=None, style=None, width=2.0):
        return {"id": rid, "class": cls, "width": width, "pts": pts,
                "node_ids": list(range(len(pts))), "path_kind": kind,
                "crossing_style": style}

    # ---- 1. a zebra across a 7 m street becomes paint, not a ribbon --------
    zebra = road(1, [(10.0, -4.5), (10.0, 4.5)], kind="crossing", style="zebra")
    street = road(2, [(0.0, 0.0), (60.0, 0.0)], cls="residential", width=7.0)
    roads2, crossings, info = apply([zebra, street])
    assert roads2 == [street], "the crossing way must not survive as a road"
    assert info["crossings"] == 1 and len(crossings) == 1
    c = crossings[0]
    assert abs(c["center"][0] - 10.0) < 1e-9 and abs(c["center"][1]) < 1e-9
    assert abs(c["axis"][1] - 1.0) < 1e-9 and abs(c["axis"][0]) < 1e-9
    assert abs(c["span"] - 9.0) < 1e-9 and c["style"] == "zebra"
    print(f"test 1 (zebra -> crossing record at {c['center']}, "
          f"axis {c['axis']}, span {c['span']:.1f} m) OK")

    # ---- 2. styles ---------------------------------------------------------
    sig = road(3, [(0, -5), (0, 5)], kind="crossing", style="signals")
    plain = road(4, [(20, -5), (20, 5)], kind="crossing", style="plain")
    untagged = road(5, [(40, -5), (40, 5)], kind="crossing", style=None)
    _r, cs, _i = apply([sig, plain, untagged])
    assert [c["style"] for c in cs] == ["signals", "plain", "zebra"], \
        [c["style"] for c in cs]
    print("test 2 (crossing styles: signals / plain / default zebra) OK")

    # ---- 3. islands and aisles are dropped outright ------------------------
    isl = road(6, [(0, 0), (3, 0)], kind="traffic_island")
    aisle = road(7, [(0, 0), (20, 0)], kind="access_aisle")
    roads2, cs, info = apply([isl, aisle])
    assert roads2 == [] and cs == [] and info["dropped_islands"] == 2
    print("test 3 (traffic islands + access aisles dropped) OK")

    # ---- 4. a mis-tagged 120 m "crossing" stays a path ---------------------
    longway = road(8, [(0, 0), (60, 0), (120, 0)], kind="crossing", style="zebra")
    roads2, cs, info = apply([longway])
    assert roads2 == [longway] and not cs and info["kept_long_crossings"] == 1
    print("test 4 (over-long crossing kept as a path) OK")

    # ---- 5. sidewalks pass through for roadmerge, orphans get flagged ------
    sw1 = road(9, [(0, 3), (60, 3)], kind="sidewalk")
    sw2 = road(10, [(0, -3), (60, -3)], kind="sidewalk")
    roads2, cs, info = apply([sw1, sw2, street])
    assert len(roads2) == 3 and info["sidewalk_ways"] == 2
    n = mark_sidewalks(roads2, absorbed_ids={9})
    assert n == 1 and sw2.get("orphan_sidewalk") and "orphan_sidewalk" not in sw1
    print("test 5 (sidewalk ways deferred to roadmerge; orphans flagged) OK")

    # ---- 6. plain roads are untouched, order preserved --------------------
    a = road(11, [(0, 0), (10, 0)], cls="residential", width=7.0)
    b = road(12, [(0, 5), (10, 5)], cls="service", width=4.0)
    roads2, cs, info = apply([a, zebra, b])
    assert roads2 == [a, b] and len(cs) == 1
    assert all(r is o for r, o in zip(roads2, [a, b])), "same objects"
    print("test 6 (non-pedestrian ways untouched, order preserved) OK")

    print("ALL pathpolicy.py self-tests passed")
