"""decals.py — road-surface detail: manholes, gullies, patches, seams, scuffs.

Pure module (stdlib + geom only, no bpy). PLAN.md §7 item 1.2.

A swept carriageway is a perfectly uniform ribbon, and uniformity is what makes
a procedural road read as a placeholder no matter how good the texture is. Real
tarmac carries a century of interventions: utility covers, trench reinstatements
in slightly wrong-coloured asphalt, crack seams tarred over, rubber laid down
where everyone brakes. This module scatters those onto the SegDescs the sweep
already produced.

Everything is a flat quad riding the carriageway surface at DECAL_LIFT, sampled
through the same crown/superelevation formula profile.py uses, so a decal on a
banked curve banks with it. Placement is a deterministic FNV-1a hash of
(road id, station) — no random, no time, stable across rebuilds.

Coordinates: metres, X=east, Y=north, Z=up.
"""
import math

try:
    from . import geom, profile, vegetation
except ImportError:  # direct `python3 decals.py` run
    import geom
    import profile
    import vegetation

hash01 = vegetation.hash01s

# ---- vertical stack ---------------------------------------------------------
# Below profile.Y_MARK (0.055) so paint always wins where they overlap, above
# the asphalt by enough to survive depth precision at city scale.
DECAL_LIFT = 0.022

# ---- what gets scattered, and how often -------------------------------------
MANHOLE_EVERY = 46.0     # mean metres between utility covers on a carriageway
MANHOLE_R = 0.32         # cover radius (m); 0.6 m dia is the common UK/EU size
MANHOLE_SEGS = 12
GULLY_EVERY = 32.0       # drainage gullies, in the gutter, both sides
GULLY_L, GULLY_W = 0.45, 0.30
PATCH_EVERY = 58.0       # trench reinstatement / pothole repair
PATCH_L = (1.6, 5.0)     # length range along travel
PATCH_W = (0.9, 2.4)     # width range across
SEAM_EVERY = 34.0        # tarred crack seam across the carriageway
SEAM_W = 0.10
SCUFF_EVERY = 26.0       # braking rubber, in the wheel paths
SCUFF_L, SCUFF_W = 3.2, 0.55

# Not every station gets its feature — these are the accept rates, so density
# reads as irregular rather than metronomic.
ACCEPT = {"manhole": 0.55, "gully": 0.7, "patch": 0.45, "seam": 0.5,
          "scuff": 0.35}

MIN_LEN = 14.0           # segments shorter than this get nothing
EDGE_CLEAR = 0.35        # keep decals off the carriageway edge
JUNCTION_CLEAR = 1.5     # ... and clear of the trimmed mouth

# Classes worth detailing. Footways/plazas have their own surface story and
# service roads are usually too narrow to place anything sensibly.
DECAL_CLASSES = frozenset((
    "motorway", "trunk", "primary", "secondary", "tertiary",
    "residential", "unclassified", "living_street"))

_PAVER_SURFACES = frozenset(("cobble", "cobblestone", "paving_stones", "sett"))


def _lerp2(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


class _Ribbon:
    """Arc-length sampler over one SegDesc: station -> point, dir, surface z.

    Mirrors profile._surf_z so a decal sits exactly on the swept asphalt
    (crown 2 %, superelevation, both faded within TAPER_M of each end) instead
    of on the flat centreline elevation.
    """

    def __init__(self, seg):
        self.pts = list(seg.get("pts") or [])
        self.elev = [float(z) for z in (seg.get("elev") or [])][:len(self.pts)]
        while len(self.elev) < len(self.pts):
            self.elev.append(self.elev[-1] if self.elev else 0.0)
        self.cum = geom.arc_lengths(self.pts)
        self.length = self.cum[-1] if self.cum else 0.0
        self.half = max(0.5, float(seg.get("width") or 7.0) / 2.0)
        self.crown = profile.CROWN_SLOPE * self.half
        self.fade = [geom.smoothstep(min(c, self.length - c) / profile.TAPER_M)
                     for c in self.cum]
        self.bank = [-profile.SUPERELEV_MAX
                     * max(-1.0, min(1.0, k / profile.SUPERELEV_FULL_CURV))
                     for k in profile._curvatures(self.pts)]

    def at(self, s):
        """station -> ((x, y), (dx, dy) unit, fade, bank) on the centreline."""
        s = max(0.0, min(self.length, s))
        i = 1
        while i < len(self.cum) - 1 and self.cum[i] < s:
            i += 1
        span = self.cum[i] - self.cum[i - 1]
        t = 0.0 if span <= 1e-12 else (s - self.cum[i - 1]) / span
        p = _lerp2(self.pts[i - 1], self.pts[i], t)
        dx = self.pts[i][0] - self.pts[i - 1][0]
        dy = self.pts[i][1] - self.pts[i - 1][1]
        ln = math.hypot(dx, dy) or 1.0
        e = geom.lerp(self.elev[i - 1], self.elev[i], t)
        f = geom.lerp(self.fade[i - 1], self.fade[i], t)
        b = geom.lerp(self.bank[i - 1], self.bank[i], t)
        return p, (dx / ln, dy / ln), e, f, b

    def surface(self, s, lat):
        """World (x, y, z) at station s, lateral offset lat, ON the asphalt.

        lat is POSITIVE-LEFT, matching geom.offset_polyline and profile.py's
        band laterals. Getting this backwards mirrors the superelevation term,
        which floats or sinks edge decals by up to 2·bank·half on a tight curve
        even though it looks perfect on every straight road.
        """
        (px, py), (dx, dy), e, f, b = self.at(s)
        lx, ly = -dy, dx                      # left normal of travel
        ln = max(-1.0, min(1.0, lat / self.half))
        z = e + f * (self.crown * (1.0 - ln * ln) + b * self.half * ln)
        return (px + lx * lat, py + ly * lat, z + DECAL_LIFT)


def _quad(md, rib, s0, s1, t0, t1, mat, uv_metres=True):
    """Rectangle in ribbon-local (station, lateral) space → one MeshData face.

    UVs are metres from the patch centre so materials can be metre-true
    (the manhole's concentric ribs rely on it).
    """
    corners = ((s0, t0), (s1, t0), (s1, t1), (s0, t1))
    cs, ct = (s0 + s1) / 2.0, (t0 + t1) / 2.0
    base = len(md["verts"])
    pts3 = [rib.surface(s, t) for s, t in corners]
    ring = [(p[0], p[1]) for p in pts3]
    if geom.ring_area_signed(ring) < 0:       # keep +Z winding
        pts3 = pts3[::-1]
        corners = corners[::-1]
    md["verts"].extend(pts3)
    md["faces"].append(list(range(base, base + 4)))
    md["mats"].append(mat)
    md["uvs"].append([(s - cs, t - ct) if uv_metres else (0.0, 0.0)
                      for s, t in corners])


def _disc(md, rib, s, lat, r, mat, segs=MANHOLE_SEGS):
    """Regular polygon on the carriageway (utility cover), UV in metres."""
    base = len(md["verts"])
    ring2 = []
    for k in range(segs):
        a = 2.0 * math.pi * k / segs
        ds, dt = r * math.cos(a), r * math.sin(a)
        md["verts"].append(rib.surface(s + ds, lat + dt))
        ring2.append((ds, dt))
    idx = list(range(base, base + segs))
    world = [(md["verts"][i][0], md["verts"][i][1]) for i in idx]
    if geom.ring_area_signed(world) < 0:
        idx.reverse()
        ring2.reverse()
    for k in range(1, segs - 1):
        md["faces"].append([idx[0], idx[k], idx[k + 1]])
        md["mats"].append(mat)
        md["uvs"].append([ring2[0], ring2[k], ring2[k + 1]])


def _stations(rid, kind, length, every, s0, s1):
    """Deterministic jittered stations in [s0, s1], mean spacing `every`.

    Yields (station, hash) so callers can derive sizes/offsets from the same
    stable stream.
    """
    if s1 - s0 < 1.0:
        return
    n = max(1, int((s1 - s0) / every))
    step = (s1 - s0) / n
    for k in range(n):
        h = hash01(f"{rid}:{kind}:{k}")
        if h > ACCEPT[kind]:
            continue
        j = hash01(f"{rid}:{kind}j:{k}")
        s = s0 + step * (k + 0.15 + 0.7 * j)
        if s0 <= s <= s1:
            yield s, h


def build_decals(seg):
    """SegDesc -> MeshData of road-surface decals (empty for unsuitable segs)."""
    md = geom.new_meshdata()
    md["uvs"] = []
    if seg.get("internal") or seg.get("bridge"):
        return md            # a bridge deck has no buried services to open up
    if seg.get("cls") not in DECAL_CLASSES:
        return md
    if (seg.get("surface") or "") in _PAVER_SURFACES:
        return md            # cobbles carry their own story
    pts = seg.get("pts") or []
    if len(pts) < 2:
        return md
    rib = _Ribbon(seg)
    if rib.length < MIN_LEN:
        return md

    rid = seg.get("road_idx", 0)
    half = rib.half
    s0 = JUNCTION_CLEAR if seg.get("j_start") is not None else 0.5
    s1 = rib.length - (JUNCTION_CLEAR if seg.get("j_end") is not None else 0.5)
    if s1 - s0 < 4.0:
        return md
    inner = max(0.0, half - EDGE_CLEAR)

    # --- utility covers: anywhere on the carriageway, biased off-centre ------
    for s, h in _stations(rid, "manhole", rib.length, MANHOLE_EVERY, s0, s1):
        lat = (hash01(f"{rid}:mhl{s:.1f}") * 2.0 - 1.0) * max(0.0,
                                                              inner - MANHOLE_R)
        _disc(md, rib, s, lat, MANHOLE_R, "manhole")

    # --- gullies: in the gutter, hard against the kerb ----------------------
    if half >= 2.6:
        for s, h in _stations(rid, "gully", rib.length, GULLY_EVERY, s0, s1):
            side = 1.0 if h < ACCEPT["gully"] / 2.0 else -1.0
            lat = side * (half - 0.32)
            _quad(md, rib, s - GULLY_L / 2.0, s + GULLY_L / 2.0,
                  lat - GULLY_W / 2.0, lat + GULLY_W / 2.0, "manhole")

    # --- trench reinstatements: mismatched asphalt rectangles ---------------
    for s, h in _stations(rid, "patch", rib.length, PATCH_EVERY, s0, s1):
        ln = geom.lerp(PATCH_L[0], PATCH_L[1], hash01(f"{rid}:pl{s:.1f}"))
        wd = geom.lerp(PATCH_W[0], PATCH_W[1], hash01(f"{rid}:pw{s:.1f}"))
        wd = min(wd, inner * 1.6)
        lat = (hash01(f"{rid}:pt{s:.1f}") * 2.0 - 1.0) * max(0.0, inner - wd / 2.0)
        a, b = max(s0, s - ln / 2.0), min(s1, s + ln / 2.0)
        if b - a > 0.4:
            _quad(md, rib, a, b, lat - wd / 2.0, lat + wd / 2.0, "road_patch")

    # --- crack seams: tar poured across, full width -------------------------
    for s, h in _stations(rid, "seam", rib.length, SEAM_EVERY, s0, s1):
        skew = (hash01(f"{rid}:sk{s:.1f}") - 0.5) * 1.6   # never quite square
        _quad(md, rib, s - SEAM_W / 2.0 + skew, s + SEAM_W / 2.0 + skew,
              -inner, inner, "tar_seam")

    # --- braking rubber: in the wheel paths of the nearer lane --------------
    if half >= 2.8:
        for s, h in _stations(rid, "scuff", rib.length, SCUFF_EVERY, s0, s1):
            side = 1.0 if hash01(f"{rid}:sc{s:.1f}") < 0.5 else -1.0
            lat = side * min(inner - SCUFF_W, half * 0.5)
            a, b = max(s0, s - SCUFF_L / 2.0), min(s1, s + SCUFF_L / 2.0)
            if b - a > 0.5:
                _quad(md, rib, a, b, lat - SCUFF_W / 2.0, lat + SCUFF_W / 2.0,
                      "tyre_scuff")
    return md


# ============================================================================
# Self-tests — python3 decals.py (no bpy)
# ============================================================================
if __name__ == "__main__":
    def mk(pts, elev=None, cls="secondary", width=9.0, road_idx=1, **kw):
        seg = {"road_idx": road_idx, "cls": cls, "width": width, "lanes": 2,
               "oneway": False, "bridge": False, "layer": 0, "name": None,
               "surface": None, "pts": pts,
               "elev": list(elev) if elev is not None else [0.0] * len(pts),
               "j_start": None, "j_end": None, "internal": False}
        seg.update(kw)
        return seg

    def check(md, label):
        assert len(md["mats"]) == len(md["faces"]), label
        assert len(md["uvs"]) == len(md["faces"]), label
        nv = len(md["verts"])
        for f in md["faces"]:
            assert all(0 <= i < nv for i in f), label
        for v in md["verts"]:
            assert all(math.isfinite(c) for c in v), f"{label}: NaN {v}"
        for f, uv in zip(md["faces"], md["uvs"]):
            assert len(uv) == len(f), label

    def face_pts(md, fi):
        return [md["verts"][i] for i in md["faces"][fi]]

    def local(rib, p):
        """World point -> (station, lateral) on a straight E-W ribbon at y=0.
        Travel is +x, so left-positive lateral is +y."""
        return p[0], p[1]

    LEN = 300.0
    straight = [(float(x), 0.0) for x in range(0, int(LEN) + 1, 10)]

    # ---- 1. a long arterial gets all five decal kinds -----------------------
    seg = mk(straight, width=9.0)
    md = build_decals(seg)
    check(md, "arterial")
    kinds = set(md["mats"])
    assert kinds == {"manhole", "road_patch", "tar_seam", "tyre_scuff"}, kinds
    assert len(md["faces"]) > 20, len(md["faces"])
    assert build_decals(seg) == md, "determinism"
    # a different road id gives a different scatter (not a repeated stamp)
    other = build_decals(mk(straight, width=9.0, road_idx=77))
    assert other != md, "scatter must vary per road"
    print(f"  arterial: {len(md['faces'])} decal faces, kinds {sorted(kinds)}")

    # ---- 2. everything rides the carriageway, nothing hangs off the edge ----
    rib = _Ribbon(seg)
    half = 4.5
    for fi in range(len(md["faces"])):
        for p in face_pts(md, fi):
            s, lat = local(rib, p)
            assert -0.01 <= s <= LEN + 0.01, (s, md["mats"][fi])
            assert abs(lat) <= half + 1e-6, (lat, md["mats"][fi])
            # flat road: decals sit exactly one DECAL_LIFT above the crown
            ln = max(-1.0, min(1.0, lat / half))
            f = geom.smoothstep(min(s, LEN - s) / profile.TAPER_M)
            want = f * (profile.CROWN_SLOPE * half * (1.0 - ln * ln)) + DECAL_LIFT
            assert abs(p[2] - want) < 1e-6, (md["mats"][fi], p[2], want)
    # ... and below the paint, so markings always win an overlap
    assert DECAL_LIFT < profile.Y_MARK
    print(f"  all {len(md['faces'])} faces on the crowned surface, "
          f"lift {DECAL_LIFT} < paint {profile.Y_MARK}")

    # ---- 3. junction clearance ---------------------------------------------
    jseg = mk(straight, width=9.0)
    jseg["j_start"], jseg["j_end"] = 0, 1
    jmd = build_decals(jseg)
    check(jmd, "junction clearance")
    for fi in range(len(jmd["faces"])):
        for p in face_pts(jmd, fi):
            s, _lat = local(rib, p)
            assert JUNCTION_CLEAR - 0.6 <= s <= LEN - JUNCTION_CLEAR + 0.6, \
                (s, jmd["mats"][fi])
    print("  junction mouths kept clear")

    # ---- 4. exclusions ------------------------------------------------------
    assert not build_decals(mk(straight, cls="footway"))["faces"]
    assert not build_decals(mk(straight, cls="service"))["faces"]
    assert not build_decals(mk(straight, surface="cobble"))["faces"]
    assert not build_decals(mk(straight, bridge=True))["faces"]
    assert not build_decals(mk(straight, internal=True))["faces"]
    assert not build_decals(mk([(0.0, 0.0), (9.0, 0.0)]))["faces"]  # too short
    narrow = build_decals(mk(straight, width=4.0, cls="residential"))
    check(narrow, "narrow")
    assert "tyre_scuff" not in narrow["mats"], "no wheel paths on a 4 m street"
    print("  exclusions OK (paths/service/cobble/bridge/internal/short/narrow)")

    # ---- 5. manhole discs are round and metre-true --------------------------
    mh = [i for i, m in enumerate(md["mats"]) if m == "manhole"]
    assert mh, "no covers"
    ring = face_pts(md, mh[0])
    cx = sum(p[0] for p in ring) / len(ring)
    cy = sum(p[1] for p in ring) / len(ring)
    for p in ring:
        d = math.hypot(p[0] - cx, p[1] - cy)
        assert d <= MANHOLE_R + 1e-6, d
    uvr = max(math.hypot(u, v) for uv in md["uvs"] for u, v in uv
              if True) if md["uvs"] else 0
    assert uvr > 0.0
    print(f"  {len(mh)} cover triangles, radius <= {MANHOLE_R} m")

    # ---- 6. banked curve: decals bank the SAME way profile.py sweeps -------
    cpts = [(60.0 * math.cos(math.radians(a)), 60.0 * math.sin(math.radians(a)))
            for a in range(0, 91, 3)]
    cseg = mk(cpts, cls="primary", width=11.0, road_idx=5)
    crib = _Ribbon(cseg)
    mid = crib.length / 2.0
    ch = crib.half
    # left turn (+curvature) → bank is negative → the OUTER (right) edge lifts.
    # Cross-check against profile's own formula, which takes positive-LEFT
    # laterals: a mirrored convention passes every straight-road test and
    # silently floats edge decals here.
    class _Ctx(dict):
        pass
    pctx = profile._seg_ctx(cseg)
    i_mid = min(range(len(pctx["cum"])),
                key=lambda i: abs(pctx["cum"][i] - mid))
    for lat in (-ch + 0.5, 0.0, ch - 0.5):
        want = profile._surf_z(pctx, i_mid, lat / ch)
        got = crib.surface(pctx["cum"][i_mid], lat)[2] - DECAL_LIFT
        assert abs(got - want) < 1e-6, (lat, got, want)
    assert crib.surface(mid, -ch + 0.5)[2] > crib.surface(mid, ch - 0.5)[2] + 0.2, \
        "superelevation missing or mirrored on a left-hand curve"
    cmd = build_decals(cseg)
    check(cmd, "curve")
    assert cmd["faces"], "curve got no decals"
    zs = [v[2] for v in cmd["verts"]]
    assert all(math.isfinite(z) for z in zs)
    lo = crib.surface(mid, ch)[2] - 0.02
    hi = crib.surface(mid, -ch)[2] + 0.02
    assert lo <= min(zs) and max(zs) <= hi, (min(zs), max(zs), lo, hi)
    print(f"  curve: {len(cmd['faces'])} faces, z {min(zs):.3f}..{max(zs):.3f}, "
          f"matches profile._surf_z exactly")

    # ---- 7. sloped segment: decals track the elevation profile -------------
    ramp = mk([(0.0, 0.0), (100.0, 0.0), (200.0, 0.0)], elev=[0.0, 5.0, 10.0],
              road_idx=9)
    rmd = build_decals(ramp)
    check(rmd, "ramp")
    for fi in range(len(rmd["faces"])):
        for p in face_pts(rmd, fi):
            assert abs(p[2] - (p[0] * 0.05 + DECAL_LIFT)) < 0.25, p
    print("  sloped segment tracked")

    print("ALL decals.py self-tests passed")
