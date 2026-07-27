"""diag_topology.py — road-graph topology + footprint-overlap report.

The measurement basis for specs/roads-v3-junctions-and-surfaces.md. Pure Python
(no bpy): runs the real pre-mesh pipeline (roadprep -> elevation.solve ->
roadnet.build_network) on live or cached Overpass data and reports every defect
class that makes junctions render badly.

    python3 tools/diag_topology.py                       # Prague 400 m, cached
    python3 tools/diag_topology.py --lat 51.5055 --lon -0.0754 --radius 600
    python3 tools/diag_topology.py --json out.json --gate

--gate exits 1 when a metric is worse than the spec §5 threshold, so the
headless matrix can use this as a commit gate.
"""
import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(os.path.dirname(HERE), "citybuilder_osm")
sys.path.insert(0, PKG)   # import the pure modules without pulling in bpy

import elevation  # noqa: E402
import geom  # noqa: E402
import junction_kit  # noqa: E402
import overpass  # noqa: E402
import profile as roadprofile  # noqa: E402
import roadprep  # noqa: E402
import roadnet  # noqa: E402

DRIVABLE = {"motorway", "trunk", "primary", "secondary", "tertiary",
            "residential", "unclassified", "living_street", "service"}
PEDESTRIAN = {"footway", "path", "cycleway", "steps", "pedestrian", "track",
              "bridleway"}

# spec §5 gates: metric -> (worse_than, label)
GATES = {
    "interior_intersections": (0, "intersections at way-interior nodes"),
    "frame_overlap_pct": (0.5, "ribbon length inside an unrelated frame (%)"),
    "pads_tiny": (0, "junction pads under 8 m2"),
    "junction_pads_colliding": (0, "junction pairs whose pads collide"),
    "pads_self_intersecting": (0, "junction pads whose ring self-intersects"),
    "pads_fallback": (0, "junctions that fell back to a convex-hull pad"),
    "weld_error_mm": (1.0, "pad-to-ribbon weld error (mm)"),
    "band_error_mm": (1.0, "kerb band width error around a return (mm)"),
}


# ---------------------------------------------------------------- data loading

def load_graph(lat, lon, radius, cache_dir, refresh=False):
    """(graph, elements) for a location, memoised as raw Overpass JSON on disk."""
    os.makedirs(cache_dir, exist_ok=True)
    key = f"osm_{lat:.4f}_{lon:.4f}_{int(radius)}.json"
    path = os.path.join(cache_dir, key)
    if os.path.exists(path) and not refresh:
        elements = json.load(open(path))
    else:
        south, west, north, east = geom.bbox_around(lat, lon, radius)
        elements = overpass.fetch(south, west, north, east)
        json.dump(elements, open(path, "w"))
    to_xy = geom.make_projector(lat, lon)
    graph = overpass.parse(elements, to_xy,
                           center={"lat": lat, "lon": lon, "radius": radius})
    return graph, elements, path


# ------------------------------------------------------------- topology probes

def node_topology(roads):
    """Endpoint vs interior sharing of OSM node ids across road ways.

    Returns (report dict, t_stems Counter, x_through Counter). A "T-stem" is a
    way that ENDS on another way's interior node; an "X-through" is two ways
    both passing through one node. Neither is visible to roadnet, which keys
    junctions off endpoints only.
    """
    end_of = defaultdict(list)
    int_of = defaultdict(list)
    cls_of = {}
    for i, r in enumerate(roads):
        nids = r.get("node_ids") or []
        if len(nids) < 2:
            continue
        cls_of[i] = r.get("class")
        end_of[nids[0]].append(i)
        end_of[nids[-1]].append(i)
        for n in nids[1:-1]:
            int_of[n].append(i)

    t_stems, x_through = Counter(), Counter()
    for n, hosts in int_of.items():
        for e in end_of.get(n, ()):
            for h in hosts:
                if e != h:
                    t_stems[(cls_of.get(e), cls_of.get(h))] += 1
        for i in range(len(hosts)):
            for j in range(i + 1, len(hosts)):
                x_through[(cls_of.get(hosts[i]), cls_of.get(hosts[j]))] += 1

    def both_drivable(counter):
        return sum(v for k, v in counter.items()
                   if k[0] in DRIVABLE and k[1] in DRIVABLE)

    endpoint_nodes = sum(1 for n, ris in end_of.items()
                         if len(ris) + len(int_of.get(n, ())) >= 2
                         and n not in int_of)
    return {
        "endpoint_junction_nodes": endpoint_nodes,
        "t_stems": sum(t_stems.values()),
        "x_through": sum(x_through.values()),
        "interior_intersections": sum(t_stems.values()) + sum(x_through.values()),
        "t_stems_drivable": both_drivable(t_stems),
        "x_through_drivable": both_drivable(x_through),
    }, t_stems, x_through


def way_classes(roads):
    """Class histogram plus the pedestrian-subtag breakdown (crossing/sidewalk).

    The subtags only exist once overpass.py carries them (Phase B1); before
    that they report as None so the row reads "n/a".
    """
    cls = Counter(r.get("class") for r in roads)
    ped = [r for r in roads if r.get("class") in PEDESTRIAN]
    have_tags = any("path_kind" in r for r in roads)
    kinds = Counter(r.get("path_kind") or "(none)" for r in ped)
    return {
        "ways": len(roads),
        "classes": dict(cls.most_common()),
        "pedestrian_ways": len(ped),
        "pedestrian_pct": 100.0 * len(ped) / max(1, len(roads)),
        "subtags_available": have_tags,
        "path_kinds": dict(kinds.most_common()) if have_tags else None,
        "crossing_ways": kinds.get("crossing", 0) if have_tags else None,
        "sidewalk_ways": kinds.get("sidewalk", 0) if have_tags else None,
    }


# ------------------------------------------------------- footprint / geometry

def _frame_half(rec):
    return roadprofile.frame_half(rec.get("width") or 7.0,
                                  rec.get("cls") or rec.get("class"),
                                  rec.get("surface"), framed=True,
                                  bridge=rec.get("bridge"), at_junction=False)


def _station_points(pts, step=2.0):
    cum = geom.arc_lengths(pts)
    total = cum[-1]
    if total <= 1e-6:
        return []
    n = max(1, int(total / step))
    out = []
    j = 1
    for k in range(n + 1):
        s = total * k / n
        while j < len(cum) - 1 and cum[j] < s:
            j += 1
        span = cum[j] - cum[j - 1]
        t = 0.0 if span <= 1e-12 else (s - cum[j - 1]) / span
        out.append((geom.lerp(pts[j - 1][0], pts[j][0], t),
                    geom.lerp(pts[j - 1][1], pts[j][1], t)))
    return out


def frame_overlap(segs, junc_of):
    """Fraction of ribbon stations that sit inside ANOTHER ribbon's finished
    footprint, where the two ribbons share no junction and no layer difference.

    This is the number behind the duplicated sidewalks and the staircase kerbs:
    two surfaces occupying the same ground at slightly different heights.
    """
    live = [s for s in segs if not s["internal"] and len(s["pts"]) >= 2
            and not s.get("bridge")]
    grid = geom.SpatialGrid(cell=32.0)
    for s in live:
        pts = s["pts"]
        for i in range(len(pts) - 1):
            grid.insert_segment(pts[i], pts[i + 1], (s, pts[i], pts[i + 1]),
                                pad=_frame_half(s) + 1.0)
    samples = hits = 0
    pairs = Counter()
    worst = []
    for s in live:
        n_hit = 0
        pts_s = _station_points(s["pts"])
        for p in pts_s:
            samples += 1
            for (t, a, b) in grid.query(p[0], p[1]):
                if t is s or t["road_idx"] == s["road_idx"]:
                    continue
                if junc_of[s["road_idx"]] & junc_of[t["road_idx"]]:
                    continue
                if (t.get("layer") or 0) != (s.get("layer") or 0):
                    continue
                if geom.seg_point_dist(p, a, b)[0] < _frame_half(t) - 0.05:
                    hits += 1
                    n_hit += 1
                    pairs[tuple(sorted((s["cls"], t["cls"])))] += 1
                    break
        if pts_s and n_hit / len(pts_s) > 0.5:
            worst.append((n_hit / len(pts_s), s["road_idx"], s["cls"],
                          round(geom.arc_lengths(s["pts"])[-1], 1)))
    worst.sort(reverse=True)
    return {
        "samples": samples,
        "overlapping": hits,
        "frame_overlap_pct": 100.0 * hits / max(1, samples),
        "pairs": dict(pairs.most_common(10)),
        "worst_ways": worst[:10],
    }


def _ring_self_intersects(ring, eps=1e-9):
    """Any two non-adjacent edges of a closed ring crossing → bad pad."""
    n = len(ring)

    def cross(o, a, b):
        return ((a[0] - o[0]) * (b[1] - o[1])
                - (a[1] - o[1]) * (b[0] - o[0]))

    for i in range(n):
        a1, a2 = ring[i], ring[(i + 1) % n]
        for j in range(i + 1, n):
            if j == i or (j + 1) % n == i or j == (i + 1) % n:
                continue
            b1, b2 = ring[j], ring[(j + 1) % n]
            d1 = cross(a1, a2, b1)
            d2 = cross(a1, a2, b2)
            d3 = cross(b1, b2, a1)
            d4 = cross(b1, b2, a2)
            if ((d1 > eps) != (d2 > eps)) and ((d3 > eps) != (d4 > eps)):
                return True
    return False


def junction_health(juncs):
    """Per-junction shape quality, measured on the KIT geometry that renders.

    Reports the defects roads-v3 §2 exists to remove: rings that fold over,
    corners that had to fall back to a convex hull, pads too small to be a
    junction, kerb returns clamped below a driveable radius, and any gap between
    the pad surface and the ribbon end it must weld to.
    """
    rep = {"junctions": len(juncs), "pads_le1_arm": 0, "pads_tiny": 0,
           "pads_skew": 0, "pads_self_intersecting": 0, "pads_fallback": 0,
           "returns": 0, "returns_below_min": 0, "weld_error_mm": 0.0,
           "band_error_mm": 0.0, "degree_hist": {}, "arms_hist": {},
           "family_hist": {}, "areas": []}
    rep["degree_hist"] = dict(sorted(Counter(j["degree"] for j in juncs).items()))
    rep["arms_hist"] = dict(sorted(Counter(len(j["arms"]) for j in juncs).items()))
    rep["family_hist"] = dict(sorted(Counter(junction_kit.family_of(j)
                                             for j in juncs).items()))
    worst = []
    weld = band = 0.0
    for j in juncs:
        arms = j.get("arms") or ()
        if len(arms) <= 1:
            rep["pads_le1_arm"] += 1
        try:
            lay = junction_kit.apron(j)
        except Exception:
            rep["pads_self_intersecting"] += 1
            continue
        ring = lay["ring"]
        if len(ring) < 3:
            rep["pads_tiny"] += 1
            continue
        if lay.get("fallback"):
            rep["pads_fallback"] += 1
        area = geom.ring_area_m2(ring)
        wmax = max([a["width"] for a in arms] or [4.0])
        if area < 0.6 * wmax * wmax:
            rep["pads_tiny"] += 1
        if _ring_self_intersects(ring):
            rep["pads_self_intersecting"] += 1
        # the surface must equal each arm's ribbon height ON its mouth line
        zf = junction_kit.surface_fn(j)
        for a in arms:
            if a.get("z") is None:
                continue
            for p in junction_kit.mouth_corners(a):
                weld = max(weld, abs(zf(p[0], p[1]) - float(a["z"])))
        # kerb bands must hold their width all the way round a return
        for pts, nrm, lim, aa, bb in lay["corners"]:
            rep["returns"] += 1
            arc = [(p, n) for p, n, l in zip(pts, nrm, lim) if l is not None]
            if len(arc) >= 3:
                dn = math.hypot(arc[1][1][0] - arc[0][1][0],
                                arc[1][1][1] - arc[0][1][1])
                if dn > 1e-9:
                    r_fit = math.hypot(arc[0][0][0] - arc[1][0][0],
                                       arc[0][0][1] - arc[1][0][1]) / dn
                    if r_fit < junction_kit.RETURN_R_MIN:
                        rep["returns_below_min"] += 1
            cw = junction_kit._bands_of(aa)[0]
            off = junction_kit.offset_corner(pts, nrm, lim, cw)
            for p, q, l in zip(pts, off, lim):
                if l is not None and cw > l:
                    continue          # capped on purpose (tight return)
                band = max(band, abs(math.hypot(q[0] - p[0], q[1] - p[1]) - cw))
        worst.append((round(area, 1), len(arms), [round(a["width"], 1) for a in arms],
                      (round(j["center"][0], 1), round(j["center"][1], 1))))
    rep["weld_error_mm"] = round(weld * 1000.0, 4)
    rep["band_error_mm"] = round(band * 1000.0, 4)
    worst.sort(reverse=True)
    rep["areas"] = worst[:8]
    # Pads that COLLIDE, not merely pads that are near each other: two junctions
    # 15 m apart with a real block between them are correct city. The defect is
    # a pair whose pads overlap (or leave a ribbon too short to render), which
    # roadnet's consolidation is meant to have merged into one junction.
    def reach(j):
        cx, cy = j["center"]
        r = 0.0
        for a in j.get("arms") or ():
            fh = roadprofile.frame_half(a["width"], a.get("cls"), framed=True)
            d = math.hypot(a["p"][0] - cx, a["p"][1] - cy)
            r = max(r, math.hypot(d, fh))
        return r or float(j.get("radius") or 2.0)

    reaches = [reach(j) for j in juncs]
    close = collide = 0
    for i, a in enumerate(juncs):
        for k in range(i + 1, len(juncs)):
            b = juncs[k]
            d = math.hypot(a["center"][0] - b["center"][0],
                           a["center"][1] - b["center"][1])
            if d < 20.0:
                close += 1
            if d < reaches[i] + reaches[k]:
                collide += 1
    rep["junction_pairs_close"] = close
    rep["junction_pads_colliding"] = collide
    return rep


# --------------------------------------------------------------------- report

def run(lat, lon, radius, cache_dir, refresh=False, terrain="flat"):
    graph, _els, cache_path = load_graph(lat, lon, radius, cache_dir, refresh)
    raw_roads = graph["roads"]
    out = {"where": {"lat": lat, "lon": lon, "radius": radius,
                     "cache": os.path.basename(cache_path)}}
    out["ways"] = way_classes(raw_roads)
    topo, t_stems, x_through = node_topology(raw_roads)
    out["topology"] = topo
    out["topology"]["t_stem_pairs"] = {f"{k[0]}->{k[1]}": v
                                       for k, v in t_stems.most_common(10)}
    out["topology"]["x_through_pairs"] = {f"{k[0]}x{k[1]}": v
                                          for k, v in x_through.most_common(8)}

    roads, crossings, minfo = roadprep.prepare([dict(r) for r in raw_roads])
    out["prep"] = dict(minfo)
    out["prep"]["crossing_records"] = len(crossings)
    # the same topology probe again, on the graph that actually renders: this is
    # the number the spec gates on
    post, _t2, _x2 = node_topology(roads)
    out["topology"]["interior_intersections_before"] = \
        out["topology"]["interior_intersections"]
    out["topology"]["interior_intersections"] = post["interior_intersections"]
    out["topology"]["post_t_stems"] = post["t_stems"]
    out["topology"]["post_x_through"] = post["x_through"]
    water = [a for a in graph["areas"] if a["kind"] == "water"]
    field = elevation.build_field(terrain, radius, water, seed=0,
                                  center_lat=lat, center_lon=lon)
    solve = elevation.solve(roads, field)
    net = roadnet.build_network(roads, solve, framed=True)
    segs, juncs = net["segments"], net["junctions"]
    out["pipeline"] = {
        "roads_in": len(raw_roads), "segments": len(segs),
        "internal_segments": sum(1 for s in segs if s["internal"]),
    }
    junc_of = defaultdict(set)
    for s in segs:
        for k in ("j_start", "j_end"):
            if s[k] is not None:
                junc_of[s["road_idx"]].add(s[k])
    out["overlap"] = frame_overlap(segs, junc_of)
    out["junctions"] = junction_health(juncs)
    flat = {}
    for group in ("topology", "overlap", "junctions"):
        for k, v in out[group].items():
            if isinstance(v, (int, float)):
                flat[k] = v
    out["metrics"] = flat
    return out


def _print(rep):
    w = rep["ways"]
    print(f"\n=== diag_topology  {rep['where']['lat']:.4f},{rep['where']['lon']:.4f} "
          f"r={rep['where']['radius']} m  ({rep['where']['cache']}) ===")
    print(f"\n[1] ways parsed as roads: {w['ways']}")
    for k, v in w["classes"].items():
        print(f"      {v:5d}  {k}")
    print(f"    pedestrian-class: {w['pedestrian_ways']} ({w['pedestrian_pct']:.0f} %)")
    if w["subtags_available"]:
        for k, v in (w["path_kinds"] or {}).items():
            print(f"      {v:5d}  footway/cycleway kind = {k}")
        print(f"    crossing ways (ribbons ACROSS the carriageway): {w['crossing_ways']}")
        print(f"    sidewalk ways (ribbons ON the framed sidewalk): {w['sidewalk_ways']}")
    else:
        print("    footway subtags: n/a (overpass.py does not carry them yet)")

    t = rep["topology"]
    print(f"\n[2] node sharing")
    print(f"    endpoint junction nodes (roadnet sees these): "
          f"{t['endpoint_junction_nodes']}")
    print(f"    INTERIOR-node intersections BEFORE the pre-pass: "
          f"{t.get('interior_intersections_before', t['interior_intersections'])}"
          f"  = {t['t_stems']} T-stems + {t['x_through']} X-crossings")
    print(f"    INTERIOR-node intersections AFTER  the pre-pass: "
          f"{t['interior_intersections']}"
          f"  = {t.get('post_t_stems', '?')} T-stems + "
          f"{t.get('post_x_through', '?')} X-crossings   <-- the gate")
    print(f"    ... both ways drivable: "
          f"{t['t_stems_drivable'] + t['x_through_drivable']}")
    for k, v in list(t["t_stem_pairs"].items())[:8]:
        print(f"      {v:5d}  {k}")

    p = rep["pipeline"]
    pr = rep["prep"]
    print(f"\n[3] pre-pass (roadprep): {pr['roads_in']} ways -> {pr['roads_out']}")
    print(f"    crossings -> paint: {pr['crossings']}   islands dropped: "
          f"{pr['dropped_islands']}")
    print(f"    pavements: {pr['sidewalk_ways']} tagged, "
          f"{pr['sidewalks_absorbed']} absorbed, {pr['sidewalk_orphans']} orphaned")
    print(f"    parallel ways absorbed: {pr['absorbed_paths']}   dual pairs: "
          f"{pr['dual_pairs']}")
    print(f"    ways cut at shared nodes: {pr['ways_split']} "
          f"(+{pr['parts_added']} parts, {pr['cut_nodes']} cut nodes)")
    print(f"    -> {p['segments']} segments, {p['internal_segments']} internal")

    o = rep["overlap"]
    print(f"\n[4] footprint overlap: {o['overlapping']}/{o['samples']} stations "
          f"inside an unrelated ribbon's frame ({o['frame_overlap_pct']:.2f} %)")
    for k, v in o["pairs"].items():
        print(f"      {v:5d}  {k[0]} x {k[1]}" if isinstance(k, tuple)
              else f"      {v:5d}  {k}")
    for frac, ri, cls, ln in o["worst_ways"][:6]:
        print(f"      {frac * 100:5.0f} % of road_idx {ri:<5d} {cls:<14} ({ln} m)")

    j = rep["junctions"]
    print(f"\n[5] junctions: {j['junctions']}")
    print(f"    degree {j['degree_hist']}   arms {j['arms_hist']}")
    print(f"    families {j['family_hist']}")
    print(f"    turning heads (1 arm): {j['pads_le1_arm']}   under 8 m2: "
          f"{j['pads_tiny']}   hull fallbacks: {j['pads_fallback']}"
          f"   self-intersecting: {j['pads_self_intersecting']}")
    print(f"    kerb returns: {j['returns']} ({j['returns_below_min']} below "
          f"{junction_kit.RETURN_R_MIN} m)   weld error {j['weld_error_mm']:.3f} mm"
          f"   band error {j['band_error_mm']:.3f} mm")
    print(f"    junction pads COLLIDING: {j['junction_pads_colliding']}"
          f"   (pairs within 20 m: {j['junction_pairs_close']})")
    for area, na, widths, c in j["areas"][:5]:
        print(f"      {area:8.1f} m2  arms {na}  widths {widths}  at {c}")


def _gate(rep):
    bad = []
    for key, (limit, label) in GATES.items():
        val = rep["metrics"].get(key)
        if val is None:
            continue
        if val > limit:
            bad.append(f"  FAIL {label}: {val} > {limit}")
    print("\n[gate] " + ("all thresholds met" if not bad else "FAILED"))
    for line in bad:
        print(line)
    return 0 if not bad else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--lat", type=float, default=50.0870)
    ap.add_argument("--lon", type=float, default=14.4208)
    ap.add_argument("--radius", type=float, default=400.0)
    ap.add_argument("--terrain", default="flat")
    ap.add_argument("--cache", default=os.path.join(HERE, "_osm_cache"))
    ap.add_argument("--refresh", action="store_true", help="ignore the disk cache")
    ap.add_argument("--json", dest="json_out", default=None)
    ap.add_argument("--gate", action="store_true",
                    help="exit 1 when a spec-5 threshold is exceeded")
    a = ap.parse_args(argv)
    rep = run(a.lat, a.lon, a.radius, a.cache, a.refresh, a.terrain)
    _print(rep)
    if a.json_out:
        json.dump(rep, open(a.json_out, "w"), indent=1, default=str)
        print(f"\n[json] {a.json_out}")
    return _gate(rep) if a.gate else 0


if __name__ == "__main__":
    sys.exit(main())
