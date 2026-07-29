"""profile.py — road cross-section sweeps, lane markings, bridge piers.

Pure module (no bpy): SegDesc in -> MeshData out (SPEC.md "profile.py").
Ports the app's framed-roads System 1 cross-section (specs/framed-roads.md
§1-2, §4, §6-7) to Blender Z-up: X=east, Y=north, Z=up (the app's y /
elevation axis becomes our z).

Per side, from the centreline outward (framed classes):

    asphalt half | 0.05 reveal | curb top (+0.16) | tree-lawn (+0.04)
    | footpath (+0.16) | outer skirt down to elev-0.35

Frameless classes (motorway/trunk/service/paths) get asphalt + short side
skirts only; bridge segments swap the frame for a 0.7 m deck slab, fascia
walls and 1.05 m solid parapets.

Construction: every band edge is one `geom.offset_polyline` of the segment
centreline, so all bands share the station count and seams are exact.
"""
import math
from bisect import bisect_right

try:
    from . import geom
except ImportError:  # running `python3 profile.py` outside the package
    import geom

# --- spec constants (specs/framed-roads.md unless noted) ---------------------
CROWN_SLOPE = 0.02          # §6 centre lift = 0.02 * half * (1 - ln^2)
SUPERELEV_MAX = 0.06        # §6 max 6 % bank ...
SUPERELEV_FULL_CURV = 0.02  # §6 ... reached at curvature 0.02/m (~50 m radius)
TAPER_M = 6.0               # §6 crown/bank fade to 0 within 6 m of each end
LAWN_TAPER_M = 4.0          # §2 tree-lawn tapers to 0 within 4 m of a junction
REVEAL_W = 0.05             # §1 5 cm reveal between asphalt edge and curb face
CURB_H = 0.16               # §1 FRAME_CURB_H — curb top AND footpath top
VERGE_H = 0.04              # §1 FRAME_VERGE_H — tree-lawn trough
FOUNDATION = 0.35           # §1 SIDEWALK_FOUNDATION — skirts run to elev-0.35
Y_MARK = 0.055              # §1 stack — marking strips ride surface +0.055
DASH_LEN = 3.0              # §4 dash 3 m ...
DASH_STEP = 9.0             # §4 ... every 9 m (6 m gap)
DASH_FIRST = 2.0            # §4 first dash at 2 m along
DASH_W = 0.16               # §4 dashed / single-solid centre width
EDGE_LINE_W = 0.10          # §4 motorway/trunk edge line width
EDGE_LINE_INSET = 0.3       # edge lines at ±(half - 0.3)
DOUBLE_SOLID_OFF = 0.18     # §4 double-solid ribbons at lateral ±0.18 ...
DOUBLE_SOLID_W = 0.12       # ... each 0.12 wide
# --- lane graph (v0.9) -------------------------------------------------------
# The centre line alone was the only thing painted on a two-way street, so a
# 4-lane arterial read as one enormous lane. Interior lane boundaries now get
# their own dashed line and the wider classes get edge lines.
LANE_W = 3.4                # nominal lane width; the `lanes` fallback divisor
LANE_MIN_W = 2.6            # never split a carriageway into lanes below this
LANE_MAX = 8                # sanity cap on the OSM `lanes` tag
LANE_DASH_W = 0.14          # lane separators are slightly finer than the centre
EDGE_LINE_CLASSES = ("motorway", "trunk", "primary", "secondary")
# --- junction approach markings (roads-v3 §2.5) -------------------------------
# A stop bar and a zebra belong on the APPROACH, before the junction, not inside
# the pad: that is where they are in the world, and the ribbon knows its own
# crowned, graded surface so the paint lands on it exactly. The v0.8 numbers also
# painted a zebra that covered 4.8 m of a 7 m road (stripe count max(3,
# (w-2)/1.6) at 1.6 m pitch) and a stop bar over a quarter of it.
ZEBRA_DEPTH = 3.0        # metres along travel (2.4-4 m is the real range)
ZEBRA_STRIPE_W = 0.5     # stripe width across travel
ZEBRA_PITCH = 1.0        # stripe + gap
ZEBRA_EDGE_CLEAR = 0.3   # bare asphalt left at each kerb
ZEBRA_SET_BACK = 0.4     # zebra's near edge, metres from the junction mouth
STOP_BAR_T = 0.5         # stop bar thickness along travel
STOP_BAR_GAP = 1.0       # clear gap between the stop bar and the zebra
STOP_CENTRE_CLEAR = 0.15  # bar stops this short of the centre line
STOP_KERB_CLEAR = 0.2    # ... and this short of the carriageway edge
STOP_CLASSES = ("motorway", "trunk", "primary", "secondary", "tertiary",
                "unclassified", "residential", "living_street")
APPROACH_MIN_LEN = 5.0   # a ribbon shorter than this gets no approach paint
CROSSING_MATCH_R = 14.0  # a crossing record this close to a mouth belongs to it
CROSSING_AXIS_DOT = 0.6  # ... and must run across the leg, not along it
DECK_T = 0.7                # bridge deck slab underside 0.7 below the surface
PARAPET_H = 1.05            # solid parapet height
PARAPET_W = 0.35            # solid parapet width
PIER_SPACING = 24.0         # SPEC.md bridge_piers: every ~24 m ...
PIER_MIN_CLEAR = 3.5        # ... where deck - ground > 3.5 m
PIER_ALONG = 0.45           # column plan 0.45 (along) x width*0.5 (across)
PIER_EMBED = 1.0            # column from ground-1 up to deck-0.7

# §2 per-class presets: class -> (curbW, tree-lawn vergeW, footW)
_PRESETS = {
    "primary": (0.45, 1.0, 2.4),
    "secondary": (0.42, 1.2, 2.2),
    "tertiary": (0.40, 1.3, 2.0),
    "unclassified": (0.40, 1.3, 2.0),
    "residential": (0.40, 1.6, 1.8),
    "living_street": (0.40, 1.6, 1.8),
}
_PRESET_DEFAULT = (0.40, 1.3, 2.0)

# Frameless classes: shoulders/skirts only (bridges are handled separately)
_FRAMELESS = {"motorway", "trunk", "service", "footway", "path", "cycleway",
              "pedestrian", "steps", "track", "bridleway"}

_PAVER_SURFACES = {"cobble", "cobblestone", "paving_stones", "sett"}


# ============================================================================
# Cross-section metrics (shared with roadnet.py / junctions.py / build.py)
# ============================================================================

def frame_widths(cls, surface=None, framed=True, bridge=False):
    """(curbW, vergeW, footW) for a road class — the §2 preset table.

    Frameless classes, bridges and framed=False carry no kerb furniture at all
    (asphalt + skirts / parapets only), so they return zeros. Cobbled streets
    swap the tree-lawn for a 1.5 m footpath (§2).
    """
    if bridge or not framed or cls in _FRAMELESS:
        return (0.0, 0.0, 0.0)
    curb_w, verge_w, foot_w = _PRESETS.get(cls, _PRESET_DEFAULT)
    if (surface or "") in _PAVER_SURFACES:
        return (curb_w, 0.0, 1.5)
    return (curb_w, verge_w, foot_w)


def frame_half(width, cls, surface=None, framed=True, bridge=False,
               at_junction=True):
    """Half-width of the FINISHED cross-section: carriageway + reveal + curb
    (+ tree-lawn) + footpath. This is the footprint everything else must keep
    clear of — junction trims (roadnet), verge planting and area clipping
    (build). At a junction mouth the tree-lawn has already tapered to zero
    (§2, LAWN_TAPER_M), so `at_junction` drops the verge term.
    """
    half = max(0.5, float(width or 7.0) / 2.0)
    curb_w, verge_w, foot_w = frame_widths(cls, surface, framed, bridge)
    if curb_w <= 0.0 and foot_w <= 0.0:
        return half
    if at_junction:
        verge_w = 0.0
    return half + REVEAL_W + curb_w + verge_w + foot_w


# ============================================================================
# Per-segment context: shared station arrays every band/marking samples
# ============================================================================

def _curvatures(pts):
    """Signed curvature (1/m) per station; + = left turn. Endpoints get
    0.5x their neighbour (§6 'endpoints 0.5x neighbour')."""
    n = len(pts)
    ks = [0.0] * n
    for i in range(1, n - 1):
        ax, ay = pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]
        bx, by = pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]
        la, lb = math.hypot(ax, ay), math.hypot(bx, by)
        if la < 1e-9 or lb < 1e-9:
            continue
        dth = math.atan2(ax * by - ay * bx, ax * bx + ay * by)
        ks[i] = dth / (0.5 * (la + lb))
    if n >= 3:
        ks[0] = 0.5 * ks[1]
        ks[-1] = 0.5 * ks[-2]
    return ks


def _seg_ctx(seg):
    pts = list(seg.get("pts") or [])
    n = len(pts)
    elev = [float(z) for z in (seg.get("elev") or [])][:n]
    if len(elev) < n:  # defensive: contract says aligned, pad if not
        elev += [elev[-1] if elev else 0.0] * (n - len(elev))
    cum = geom.arc_lengths(pts)
    length = cum[-1] if cum else 0.0
    half = max(0.5, float(seg.get("width") or 7.0) / 2.0)
    # §6 crossFade: crown/bank ramp to 0 within TAPER_M of each segment end
    fade = [geom.smoothstep(min(c, length - c) / TAPER_M) for c in cum]
    # §6 bank = SUPERELEV_MAX at |curvature| >= 0.02, sign = -sign(curvature)
    bank = [-SUPERELEV_MAX * max(-1.0, min(1.0, k / SUPERELEV_FULL_CURV))
            for k in _curvatures(pts)]
    # §2: tree-lawn tapers to 0 within ~4 m of a junction mouth
    taper = []
    for c in cum:
        f = 1.0
        if seg.get("j_start") is not None:
            f = min(f, c / LAWN_TAPER_M)
        if seg.get("j_end") is not None:
            f = min(f, (length - c) / LAWN_TAPER_M)
        taper.append(geom.smoothstep(max(0.0, f)))
    return {"pts": pts, "n": n, "elev": elev, "cum": cum, "length": length,
            "half": half, "fade": fade, "bank": bank, "taper": taper,
            "crown": CROWN_SLOPE * half, "offs": {}}


def _lat(d, i):
    """Lateral at station i — d may be a scalar or a per-station array."""
    return d[i] if isinstance(d, (list, tuple)) else d


def _mean_lat(d):
    return sum(d) / len(d) if isinstance(d, (list, tuple)) else d


def _off(ctx, d):
    """Cached offset polyline at signed lateral d (+ = left of travel).
    Per-station arrays (lawn taper) use offset_polyline_var, uncached."""
    if isinstance(d, (list, tuple)):
        return geom.offset_polyline_var(ctx["pts"], list(d))
    key = round(d, 6)
    poly = ctx["offs"].get(key)
    if poly is None:
        poly = list(ctx["pts"]) if abs(d) < 1e-9 else \
            geom.offset_polyline(ctx["pts"], d)
        ctx["offs"][key] = poly
    return poly


def _surf_z(ctx, i, ln):
    """Carriageway surface at station i, ln in [-1,+1] (0 = centre). §6:
    crown 0.02*half*(1-ln^2) + superelevation bank*half*ln, both faded at
    segment ends; crown is 0 at kerbs so the frame is centreline-relative."""
    return ctx["elev"][i] + ctx["fade"][i] * (
        ctx["crown"] * (1.0 - ln * ln) + ctx["bank"][i] * ctx["half"] * ln)


def _locate(ctx, s):
    """Arc position s -> (station index k, fraction t in segment k..k+1)."""
    cum = ctx["cum"]
    k = min(max(bisect_right(cum, s) - 1, 0), ctx["n"] - 2)
    span = cum[k + 1] - cum[k]
    t = 0.0 if span < 1e-9 else max(0.0, min(1.0, (s - cum[k]) / span))
    return k, t


# ============================================================================
# Mesh emitters (all winding rules assume tops CCW from +Z, walls outward)
# ============================================================================

def _top_strip(md, ctx, d_a, z_a, d_b, z_b, mat, up=True):
    """Ribbon between two band-edge laterals with per-station heights.
    UV: u = lateral metres from centreline, v = arc metres."""
    if _mean_lat(d_b) < _mean_lat(d_a):
        d_a, d_b, z_a, z_b = d_b, d_a, z_b, z_a
    pa, pb = _off(ctx, d_a), _off(ctx, d_b)
    cum, n = ctx["cum"], ctx["n"]
    base = len(md["verts"])
    md["verts"].extend((pa[i][0], pa[i][1], z_a[i]) for i in range(n))
    md["verts"].extend((pb[i][0], pb[i][1], z_b[i]) for i in range(n))
    for i in range(n - 1):
        a0, a1, b0, b1 = base + i, base + i + 1, base + n + i, base + n + i + 1
        if up:  # lower lateral runs first along travel -> CCW from +Z
            md["faces"].append([a0, a1, b1, b0])
            uv = [(_lat(d_a, i), cum[i]), (_lat(d_a, i + 1), cum[i + 1]),
                  (_lat(d_b, i + 1), cum[i + 1]), (_lat(d_b, i), cum[i])]
        else:
            md["faces"].append([b0, b1, a1, a0])
            uv = [(_lat(d_b, i), cum[i]), (_lat(d_b, i + 1), cum[i + 1]),
                  (_lat(d_a, i + 1), cum[i + 1]), (_lat(d_a, i), cum[i])]
        md["mats"].append(mat)
        md["uvs"].append(uv)


def _wall(md, ctx, d, zb, zt, mat, face_dir):
    """Vertical wall along lateral d between per-station heights zb..zt.
    face_dir +1 -> normal toward increasing lateral (left-normal side).
    UV: u = metres along, v = height (z)."""
    p = _off(ctx, d)
    cum, n = ctx["cum"], ctx["n"]
    base = len(md["verts"])
    md["verts"].extend((p[i][0], p[i][1], zb[i]) for i in range(n))
    md["verts"].extend((p[i][0], p[i][1], zt[i]) for i in range(n))
    for i in range(n - 1):
        b0, b1, t0, t1 = base + i, base + i + 1, base + n + i, base + n + i + 1
        if face_dir > 0:
            md["faces"].append([b1, b0, t0, t1])
            uv = [(cum[i + 1], zb[i + 1]), (cum[i], zb[i]),
                  (cum[i], zt[i]), (cum[i + 1], zt[i + 1])]
        else:
            md["faces"].append([b0, b1, t1, t0])
            uv = [(cum[i], zb[i]), (cum[i + 1], zb[i + 1]),
                  (cum[i + 1], zt[i + 1]), (cum[i], zt[i])]
        md["mats"].append(mat)
        md["uvs"].append(uv)


def _end_cap(md, ctx, d_lo, zt_lo, d_hi, zt_hi, zb_lo, zb_hi, mat, end):
    """Close one band's cross-section at a segment end (junction trim / dead
    end) so solids never show hollow interiors. Faces -travel at the start,
    +travel at the end."""
    if abs(_mean_lat(d_hi) - _mean_lat(d_lo)) < 1e-9:
        return
    if _mean_lat(d_hi) < _mean_lat(d_lo):
        d_lo, d_hi, zt_lo, zt_hi, zb_lo, zb_hi = \
            d_hi, d_lo, zt_hi, zt_lo, zb_hi, zb_lo
    i = ctx["n"] - 1 if end else 0
    if abs(_lat(d_hi, i) - _lat(d_lo, i)) < 1e-6:
        return  # band tapered to nothing at this end (lawn at a junction)
    lo, hi = _off(ctx, d_lo)[i], _off(ctx, d_hi)[i]
    ztl, zth, zbl, zbh = zt_lo[i], zt_hi[i], zb_lo[i], zb_hi[i]
    if abs(ztl - zbl) < 1e-9 and abs(zth - zbh) < 1e-9:
        return
    base = len(md["verts"])
    md["verts"].extend([(lo[0], lo[1], zbl), (hi[0], hi[1], zbh),
                        (hi[0], hi[1], zth), (lo[0], lo[1], ztl)])
    dl, dh = _lat(d_lo, i), _lat(d_hi, i)
    if end:
        md["faces"].append([base, base + 1, base + 2, base + 3])
        uv = [(dl, zbl), (dh, zbh), (dh, zth), (dl, ztl)]
    else:
        md["faces"].append([base + 1, base, base + 3, base + 2])
        uv = [(dh, zbh), (dl, zbl), (dl, ztl), (dh, zth)]
    md["mats"].append(mat)
    md["uvs"].append(uv)


# ============================================================================
# Cross-section assembly
# ============================================================================

def _frame_side(md, ctx, s, curb_w, verge_w, foot_w, caps, cycle_w=0.0):
    """One framed side (§1-2). s = +1 left of travel, -1 right. Every band
    is surface-relative to the centreline elevation (§7: crown is 0 at the
    kerb, superelevation is absorbed by the 5 cm reveal ramp).

    cycle_w > 0 inserts an absorbed cycle-track band (asphalt, flush with the
    curb/footpath level) between curb and lawn. The tree-lawn width tapers to
    0 within LAWN_TAPER_M of junction mouths (ctx["taper"])."""
    n, half, elev = ctx["n"], ctx["half"], ctx["elev"]
    z_edge = [_surf_z(ctx, i, 1.0 if s > 0 else -1.0) for i in range(n)]
    z_curb = [e + CURB_H for e in elev]
    z_lawn = [e + VERGE_H for e in elev]
    z_found = [e - FOUNDATION for e in elev]

    e0 = s * half
    e1 = s * (half + REVEAL_W)
    e2 = s * (half + REVEAL_W + curb_w)
    e2c = s * (half + REVEAL_W + curb_w + cycle_w)
    # lawn outer edge tapers with the per-station junction factor
    verge_i = [verge_w * ctx["taper"][i] for i in range(n)]
    tapered = any(v < verge_w - 1e-9 for v in verge_i)
    base3 = half + REVEAL_W + curb_w + cycle_w
    if verge_w > 1e-6 and tapered:
        e3 = [s * (base3 + verge_i[i]) for i in range(n)]
        e4 = [s * (base3 + verge_i[i] + foot_w) for i in range(n)]
    else:
        e3 = s * (base3 + verge_w)
        e4 = s * (base3 + verge_w + foot_w)

    # 5 cm reveal: gutter strip at road level, part of the curb piece (§1)
    _top_strip(md, ctx, e0, z_edge, e1, list(elev), "curb")
    caps.append((e0, z_edge, e1, list(elev), False))
    # curb inner face: road surface up to +0.16, extended down to the -0.35
    # foundation so it never floats (§1 SIDEWALK_FOUNDATION, §3 inner face)
    _wall(md, ctx, e1, z_found, z_curb, "curb", -s)
    _top_strip(md, ctx, e1, z_curb, e2, z_curb, "curb")
    caps.append((e1, z_curb, e2, z_curb, False))
    outer_d, outer_top = e2, z_curb
    if cycle_w > 1e-6:
        # absorbed cycle track: asphalt band flush with curb/footpath level
        _top_strip(md, ctx, e2, z_curb, e2c, z_curb, "asphalt")
        caps.append((e2, z_curb, e2c, z_curb, False))
        outer_d, outer_top = e2c, z_curb
    if verge_w > 1e-6:
        _wall(md, ctx, e2c, z_lawn, z_curb, "curb", s)      # step down 0.16->0.04
        _top_strip(md, ctx, e2c, z_lawn, e3, z_lawn, "grass")
        caps.append((e2c, z_lawn, e3, z_lawn, False))
        outer_d, outer_top = e3, z_lawn
    if foot_w > 1e-6:
        if verge_w > 1e-6:
            _wall(md, ctx, e3, z_lawn, z_curb, "sidewalk", -s)  # step back up
        _top_strip(md, ctx, e3, z_curb, e4, z_curb, "sidewalk")
        caps.append((e3, z_curb, e4, z_curb, False))
        outer_d, outer_top = e4, z_curb
    # outer skirt: band top down to elev-0.35
    _wall(md, ctx, outer_d, z_found, outer_top, "concrete", s)


def _bridge_walkways(md, ctx, caps, sidepaths=None):
    """Kerb + raised footway on each side of a bridge deck, returning the
    walkway width per side.

    sidepaths: [{"side": +1|-1, "width": m}] absorbed footways (roadmerge). A
    bridge never runs the framed-side branch, so a footway merged into a bridge
    host has to be built HERE or it disappears.

    Kept separate from _bridge_extras because a LANDMARK span suppresses the
    extras (its stone mesh owns the slab, fascia and parapets) but still needs
    its pavements — the landmark mesh has none, so otherwise the deck's
    absorbed footways would be built by nobody at all."""
    n, half = ctx["n"], ctx["half"]
    walk = {1: 0.0, -1: 0.0}
    for sp in (sidepaths or []):
        si = 1 if (sp.get("side") or 0) >= 0 else -1
        walk[si] = max(walk[si], max(0.0, float(sp.get("width") or 0.0)))
    for s in (1.0, -1.0):
        si = 1 if s > 0 else -1
        if walk[si] <= 1e-6:
            continue
        ln = 1.0 if s > 0 else -1.0
        z_edge = [_surf_z(ctx, i, ln) for i in range(n)]
        z_walk = [z + CURB_H for z in z_edge]
        outer = s * (half + walk[si])
        # kerb up off the carriageway, then the walkway out to the parapet line
        _wall(md, ctx, s * half, z_edge, z_walk, "curb", s)
        _top_strip(md, ctx, s * half, z_walk, outer, z_walk, "sidewalk")
        caps.append((s * half, z_walk, outer, z_walk, True))
    return walk


def _bridge_extras(md, ctx, caps, sidepaths=None):
    """Bridge deck extras: slab underside 0.7 down, fascia walls, and solid
    1.05 x 0.35 parapets at the outer deck edge, outboard of any walkway."""
    n, half = ctx["n"], ctx["half"]
    walk = _bridge_walkways(md, ctx, caps, sidepaths)
    # the slab spans the full structure: carriageway + both walkways
    d_out = {1: half + walk[1], -1: -(half + walk[-1])}
    z_bot = [e - DECK_T for e in ctx["elev"]]
    _top_strip(md, ctx, d_out[-1], z_bot, d_out[1], z_bot, "concrete", up=False)
    for s in (1.0, -1.0):
        si = 1 if s > 0 else -1
        ln = 1.0 if s > 0 else -1.0
        z_edge = [_surf_z(ctx, i, ln) for i in range(n)]
        outer = d_out[si]
        z_par_base = ([z + CURB_H for z in z_edge] if walk[si] > 1e-6
                      else z_edge)
        # fascia: outer deck edge down to the slab underside
        _wall(md, ctx, outer, z_bot, z_par_base, "concrete", s)
        # parapet: outer wall shares the fascia seam; inner wall stands on the
        # carriageway surface (no walkway) or on the walkway top (with one)
        d_in = outer - s * PARAPET_W
        z_in = z_par_base if walk[si] > 1e-6 else \
            [_surf_z(ctx, i, d_in / half) for i in range(n)]
        z_top = [z + PARAPET_H for z in z_par_base]
        _wall(md, ctx, d_in, z_in, z_top, "concrete", -s)
        _wall(md, ctx, outer, z_par_base, z_top, "concrete", s)
        _top_strip(md, ctx, d_in, z_top, outer, z_top, "concrete")
        for end in (0, 1):
            _end_cap(md, ctx, d_in, z_top, outer, z_top,
                     z_in, z_par_base, "concrete", end)


def sweep_road(seg, opts=None):
    """SegDesc -> MeshData ribbon: framed cross-section (framed-roads.md
    §1-2, §6-7) with crown/superelevation, frameless skirts, or a bridge
    deck. opts: {"framed": bool (default True; False forces frameless),
    "end_caps": bool (default True; caps at junction trims/dead ends),
    "bridge_extras": bool (default True; False when a landmark bridge mesh
    already provides this span's slab, fascia and parapets — see
    landmarks_gen.detect)}."""
    o = {"framed": True, "end_caps": True, "bridge_extras": True}
    if opts:
        o.update(opts)
    md = geom.new_meshdata()
    md["uvs"] = []
    pts = seg.get("pts") or []
    if seg.get("internal") or len(pts) < 2:
        return md  # internal segs emit no ribbon (junction pad covers them)
    ctx = _seg_ctx(seg)
    if ctx["length"] < 0.5:
        return md
    n, half, elev = ctx["n"], ctx["half"], ctx["elev"]
    cls = seg.get("cls") or "residential"
    bridge = bool(seg.get("bridge"))
    paver = (seg.get("surface") or "") in _PAVER_SURFACES
    road_mat = "paver" if paver else "asphalt"

    z_found = [e - FOUNDATION for e in elev]
    cap_bot = [e - DECK_T for e in elev] if bridge else z_found
    # (d_lo, ztop_lo, d_hi, ztop_hi, cap_at_junction) bands capped at both ends.
    # cap_at_junction=False bands are continued by the junction's own corner
    # bands, so capping them there would wall the footpath off with a slab of
    # concrete right inside the intersection.
    caps = []

    # carriageway: 5 lateral samples per station (edges+quarters+centre, §6)
    lats = [-half, -half / 2.0, 0.0, half / 2.0, half]
    ztab = [[_surf_z(ctx, i, d / half) for i in range(n)] for d in lats]
    for j in range(4):
        _top_strip(md, ctx, lats[j], ztab[j], lats[j + 1], ztab[j + 1], road_mat)
        caps.append((lats[j], ztab[j], lats[j + 1], ztab[j + 1], True))

    if bridge and o["bridge_extras"]:
        _bridge_extras(md, ctx, caps, seg.get("sidepaths"))
    elif bridge:
        # landmark mesh owns the slab, fascia and parapets for this span — but
        # not its pavements, so those are still ours to build
        _bridge_walkways(md, ctx, caps, seg.get("sidepaths"))
    elif cls in _FRAMELESS or not o["framed"]:
        for s in (1.0, -1.0):  # short side skirts down to elev-0.35
            edge = ztab[4] if s > 0 else ztab[0]
            _wall(md, ctx, s * half, z_found, edge, "concrete", s)
    else:
        curb_w, verge_w, foot_w = _PRESETS.get(cls, _PRESET_DEFAULT)
        if paver:
            verge_w, foot_w = 0.0, 1.5  # §2 cobble: no lawn, 1.5 m footpath
        sidepaths = {sp["side"]: sp for sp in (seg.get("sidepaths") or [])}
        median_side = seg.get("median_side") or 0
        for s in (1.0, -1.0):
            si = 1 if s > 0 else -1
            if si == median_side:
                # dual-carriageway inner side: curb only, no walk into the median
                _frame_side(md, ctx, s, curb_w, 0.0, 0.0, caps)
            else:
                sp = sidepaths.get(si)
                _frame_side(md, ctx, s, curb_w, verge_w, foot_w, caps,
                            cycle_w=sp["width"] if sp else 0.0)

    if o["end_caps"]:
        at_junction = (seg.get("j_start") is not None,
                       seg.get("j_end") is not None)
        for d_lo, zt_lo, d_hi, zt_hi, always in caps:
            for end in (0, 1):
                if not always and at_junction[end]:
                    continue  # the junction's corner band carries this band on
                _end_cap(md, ctx, d_lo, zt_lo, d_hi, zt_hi,
                         cap_bot, cap_bot, "concrete", end)
    return md


# ============================================================================
# Lane markings (§4) — flat quads riding surface + 0.055, following the
# centreline (dashes subdivided at stations)
# ============================================================================

def _mark_strip(md, ctx, d, w, s0, s1, mat):
    """One painted ribbon at lateral d, width w, arc range [s0, s1]."""
    s0, s1 = max(0.0, s0), min(s1, ctx["length"])
    if s1 - s0 < 0.05:
        return
    cum, half = ctx["cum"], ctx["half"]
    edges = [(d - w / 2.0, _off(ctx, d - w / 2.0)),
             (d + w / 2.0, _off(ctx, d + w / 2.0))]
    params = [s0] + [c for c in cum if s0 + 1e-6 < c < s1 - 1e-6] + [s1]
    base = len(md["verts"])
    for s in params:
        k, t = _locate(ctx, s)
        e = geom.lerp(ctx["elev"][k], ctx["elev"][k + 1], t)
        f = geom.lerp(ctx["fade"][k], ctx["fade"][k + 1], t)
        b = geom.lerp(ctx["bank"][k], ctx["bank"][k + 1], t)
        for dd, poly in edges:
            x = geom.lerp(poly[k][0], poly[k + 1][0], t)
            y = geom.lerp(poly[k][1], poly[k + 1][1], t)
            ln = max(-1.0, min(1.0, dd / half))
            z = e + f * (ctx["crown"] * (1.0 - ln * ln)
                         + b * half * ln) + Y_MARK
            md["verts"].append((x, y, z))
    d_lo, d_hi = edges[0][0], edges[1][0]
    for i in range(len(params) - 1):
        lo0 = base + 2 * i
        md["faces"].append([lo0, lo0 + 2, lo0 + 3, lo0 + 1])  # CCW from +Z
        md["mats"].append(mat)
        md["uvs"].append([(d_lo, params[i]), (d_lo, params[i + 1]),
                          (d_hi, params[i + 1]), (d_hi, params[i])])


def _mark_dashes(md, ctx, d, w, mat):
    """§4 dashed line: 3 m dash / 9 m step, first dash at 2 m along."""
    s = DASH_FIRST
    while s < ctx["length"] - 0.3:
        _mark_strip(md, ctx, d, w, s, s + DASH_LEN, mat)
        s += DASH_STEP


def lane_count(seg):
    """How many lanes this carriageway really has.

    The OSM `lanes` tag is trusted only when the asphalt is wide enough to hold
    that many LANE_MIN_W lanes — tagging errors otherwise paint six lines on a
    5 m residential street. Falls back to width / LANE_W.
    """
    half = max(0.5, float(seg.get("width") or 7.0) / 2.0)
    width = half * 2.0
    tagged = int(seg.get("lanes") or 0)
    if tagged <= 0:
        tagged = int(round(width / LANE_W))
    room = int(width // LANE_MIN_W)
    return max(1, min(tagged, room, LANE_MAX))


def lane_boundaries(seg):
    """Interior lane-boundary laterals in metres from the centreline.

    Excludes the carriageway edges and the centreline itself (the centre gets
    its own class-dependent treatment). Oneway carriageways divide the whole
    width; two-way ones divide each half, so the boundaries stay symmetric and
    the centre line lands exactly on 0.
    """
    half = max(0.5, float(seg.get("width") or 7.0) / 2.0)
    n = lane_count(seg)
    if n < 2:
        return []
    if seg.get("oneway"):
        lane_w = (half * 2.0) / n
        return [k * lane_w - half for k in range(1, n)]
    per_dir = max(1, n // 2)
    if per_dir < 2:
        return []
    lane_w = half / per_dir
    out = []
    for k in range(1, per_dir):
        out.extend((-k * lane_w, k * lane_w))
    return sorted(out)


def _crossing_for(seg, end, crossings):
    """The OSM crossing record that belongs to this ribbon end, if any.

    A `footway=crossing` way is a real surveyed crossing: it says a zebra exists
    here and how it is painted. `pathpolicy` turned those ways into records
    instead of ribbons; this matches one to a mouth by proximity and by its axis
    running ACROSS the leg rather than along it.
    """
    if not crossings:
        return None
    pts = seg["pts"]
    mouth = pts[0] if end == 0 else pts[-1]
    dx, dy = ((pts[1][0] - pts[0][0], pts[1][1] - pts[0][1]) if end == 0
              else (pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1]))
    ln = math.hypot(dx, dy) or 1.0
    tx, ty = dx / ln, dy / ln
    best = None
    for c in crossings:
        cx, cy = c["center"]
        d = math.hypot(cx - mouth[0], cy - mouth[1])
        if d > CROSSING_MATCH_R:
            continue
        ax, ay = c["axis"]
        if abs(ax * tx + ay * ty) > CROSSING_AXIS_DOT:
            continue                      # runs along the leg: not this crossing
        if best is None or d < best[0]:
            best = (d, c)
    return best[1] if best else None


def approach_markings(seg, crossings=None):
    """SegDesc -> MeshData: stop bar + zebra on each end that meets a junction.

    Geometry (roads-v3 §2.5), from the mouth inward along the approach:
        0.4 m clear, ZEBRA_DEPTH of zebra spanning the FULL carriageway,
        STOP_BAR_GAP clear, then a STOP_BAR_T bar across the approach half.
    The zebra's stripes run parallel to travel, which is what a zebra is, so
    every piece is a `_mark_strip` and therefore lands exactly on the ribbon's
    crowned, superelevated, graded surface — no floating paint over a surface it
    does not know.

    A surveyed `footway=crossing` (via `crossings`) marks the leg as a crossing
    and carries its style; `crossing_style='plain'` paints the stop bar only,
    `'signals'` too (a signalised crossing gets a stop line, not a zebra, in most
    of Europe). Legs with no record fall back to the class rule.
    """
    md = geom.new_meshdata()
    md["uvs"] = []
    pts = seg.get("pts") or []
    if seg.get("internal") or len(pts) < 2:
        return md
    if (seg.get("surface") or "") in _PAVER_SURFACES:
        return md                          # §2: cobbles carry no paint
    ctx = _seg_ctx(seg)
    if ctx["length"] < APPROACH_MIN_LEN:
        return md
    cls = seg.get("cls") or "residential"
    half = ctx["half"]
    length = ctx["length"]

    for end in (0, 1):
        if seg.get("j_start" if end == 0 else "j_end") is None:
            continue
        rec = _crossing_for(seg, end, crossings)
        style = (rec or {}).get("style")
        want_zebra = (style == "zebra") if rec else (
            cls in STOP_CLASSES and half * 2.0 >= 5.0)
        want_stop = cls in STOP_CLASSES or bool(rec)
        # station frame: s measured from THIS end, inward along the ribbon
        def st(s):
            return length - s if end else s

        z0 = ZEBRA_SET_BACK
        z1 = z0 + ZEBRA_DEPTH
        bar1 = z1 + STOP_BAR_GAP
        bar0 = bar1 + STOP_BAR_T
        if bar0 > length - 0.5:            # not enough approach: paint less
            if z1 > length - 0.5:
                continue
            want_stop = False
        if want_zebra:
            usable = half * 2.0 - 2.0 * ZEBRA_EDGE_CLEAR
            n = max(2, int(round(usable / ZEBRA_PITCH)))
            span = (n - 1) * ZEBRA_PITCH
            for k in range(n):
                d = -span / 2.0 + k * ZEBRA_PITCH
                lo, hi = sorted((st(z0), st(z1)))
                _mark_strip(md, ctx, d, ZEBRA_STRIPE_W, lo, hi, "marking_white")
        if want_stop:
            # right-hand traffic: the approaching half is the driver's side of
            # the centre line, which is +lateral at end 0 and -lateral at end 1
            side = 1.0 if end == 0 else -1.0
            inner = STOP_CENTRE_CLEAR
            outer = half - STOP_KERB_CLEAR
            if outer - inner > 0.4:
                d = side * (inner + outer) / 2.0
                w = outer - inner
                lo, hi = sorted((st(bar1), st(bar0)))
                _mark_strip(md, ctx, d, w, lo, hi, "marking_white")
    return md


def markings(seg):
    """SegDesc -> MeshData of painted strips (framed-roads.md §4 + lane graph).

    Centre line by class: primary/trunk double-solid yellow, secondary solid
    white, tertiary/residential/unclassified dashed white; oneway carriageways
    have no centre line at all. Every interior lane boundary gets a dashed
    separator (this is the v0.9 lane graph — before, a 4-lane arterial was
    painted exactly like a 2-lane one). Edge lines on EDGE_LINE_CLASSES.
    Cobble/paver streets get no markings (§2).
    """
    md = geom.new_meshdata()
    md["uvs"] = []
    pts = seg.get("pts") or []
    if seg.get("internal") or len(pts) < 2:
        return md
    if (seg.get("surface") or "") in _PAVER_SURFACES:
        return md
    ctx = _seg_ctx(seg)
    if ctx["length"] < DASH_FIRST + 1.0:
        return md
    cls = seg.get("cls") or "residential"
    half = ctx["half"]
    oneway = bool(seg.get("oneway"))

    if cls in EDGE_LINE_CLASSES:
        for s in (1.0, -1.0):
            _mark_strip(md, ctx, s * (half - EDGE_LINE_INSET), EDGE_LINE_W,
                        0.0, ctx["length"], "marking_white")

    for d in lane_boundaries(seg):
        _mark_dashes(md, ctx, d, LANE_DASH_W, "marking_white")

    if not oneway:
        if cls in ("primary", "trunk"):
            for d in (DOUBLE_SOLID_OFF, -DOUBLE_SOLID_OFF):
                _mark_strip(md, ctx, d, DOUBLE_SOLID_W, 0.0, ctx["length"],
                            "marking_yellow")
        elif cls == "secondary":
            _mark_strip(md, ctx, 0.0, DASH_W, 0.0, ctx["length"],
                        "marking_white")
        elif cls in ("tertiary", "residential", "unclassified", "living_street"):
            _mark_dashes(md, ctx, 0.0, DASH_W, "marking_white")
    return md


# ============================================================================
# Bridge piers (SPEC.md)
# ============================================================================

def bridge_piers(seg, ground_z):
    """Rectangular concrete columns (plan 0.45 x width*0.5) under a bridge
    SegDesc, spaced ~24 m, only where deck - ground > 3.5 m; each runs from
    ground-1 up to deck-0.7 (the slab underside). ground_z: (x, y) -> z."""
    md = geom.new_meshdata()
    pts = seg.get("pts") or []
    if not seg.get("bridge") or seg.get("internal") or len(pts) < 2:
        return md
    ctx = _seg_ctx(seg)
    length = ctx["length"]
    if length < 1.0:
        return md
    width = ctx["half"] * 2.0
    # At least TWO spans, i.e. at least one column: a raised deck shorter than
    # ~36 m used to round to a single span, and `range(1, 1)` is empty — so the
    # short bridges that needed support most got none and read as a slab
    # floating over the street. The clearance test below still skips columns
    # under a deck that is riding the ground.
    n_spans = max(2, int(round(length / PIER_SPACING)))
    for k in range(1, n_spans):
        s = length * k / n_spans
        i, t = _locate(ctx, s)
        px = geom.lerp(pts[i][0], pts[i + 1][0], t)
        py = geom.lerp(pts[i][1], pts[i + 1][1], t)
        deck = geom.lerp(ctx["elev"][i], ctx["elev"][i + 1], t)
        g = float(ground_z(px, py))
        if deck - g <= PIER_MIN_CLEAR:
            continue
        top, bot = deck - DECK_T, g - PIER_EMBED
        if top - bot < 0.2:
            continue
        dx, dy = pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]
        dl = math.hypot(dx, dy) or 1.0
        tx, ty = dx / dl, dy / dl
        nx, ny = -ty, tx
        ha = PIER_ALONG / 2.0        # half extent along travel
        hc = width * 0.5 / 2.0       # half extent across (column is width*0.5)
        ring = [(px + tx * ha + nx * hc, py + ty * ha + ny * hc),
                (px - tx * ha + nx * hc, py - ty * ha + ny * hc),
                (px - tx * ha - nx * hc, py - ty * ha - ny * hc),
                (px + tx * ha - nx * hc, py + ty * ha - ny * hc)]
        geom.add_prism(md, ring, bot, top, "concrete", mat_top="concrete")
    return md


# ============================================================================
# Self-tests — python3 profile.py (no bpy)
# ============================================================================
if __name__ == "__main__":
    def mk(pts, elev=None, cls="residential", width=8.0, lanes=2,
           oneway=False, bridge=False, surface=None, internal=False):
        return {"road_idx": 0, "cls": cls, "width": width, "lanes": lanes,
                "oneway": oneway, "bridge": bridge,
                "layer": 1 if bridge else 0, "name": None, "surface": surface,
                "pts": pts,
                "elev": list(elev) if elev is not None else [0.0] * len(pts),
                "j_start": None, "j_end": None, "internal": internal}

    def check(md, label):
        assert len(md["mats"]) == len(md["faces"]), f"{label}: mats!=faces"
        if md["uvs"] is not None:
            assert len(md["uvs"]) == len(md["faces"]), f"{label}: uvs!=faces"
            for f, uv in zip(md["faces"], md["uvs"]):
                assert uv is None or len(uv) == len(f), f"{label}: uv corners"
        nv = len(md["verts"])
        for v in md["verts"]:
            assert all(math.isfinite(c) for c in v), f"{label}: NaN/inf vert"
        for f in md["faces"]:
            assert all(0 <= i < nv for i in f), f"{label}: index range"

    def face_area(verts, f):
        ax, ay, az = verts[f[0]]
        s = 0.0
        for i in range(1, len(f) - 1):
            bx, by, bz = verts[f[i]]
            cx, cy, cz = verts[f[i + 1]]
            ux, uy, uz = bx - ax, by - ay, bz - az
            vx, vy, vz = cx - ax, cy - ay, cz - az
            crx, cry, crz = (uy * vz - uz * vy, uz * vx - ux * vz,
                             ux * vy - uy * vx)
            s += 0.5 * math.sqrt(crx * crx + cry * cry + crz * crz)
        return s

    def runs(md):
        """Count contiguous painted runs (dashes/solids) per lateral group."""
        groups = {}
        for uv in md["uvs"]:
            us = [c[0] for c in uv]
            vs = [c[1] for c in uv]
            key = round(sum(us) / len(us), 3)
            groups.setdefault(key, []).append((min(vs), max(vs)))
        total = 0
        for spans in groups.values():
            spans.sort()
            end = -1e18
            for lo, hi in spans:
                if lo > end + 1e-4:
                    total += 1
                end = max(end, hi)
        return total

    # --- 1. straight 100 m residential, flat ------------------------------
    pts = [(float(x), 0.0) for x in range(0, 101, 4)]
    seg = mk(pts)  # width 8 -> half 4
    md = sweep_road(seg)
    check(md, "residential sweep")
    assert len(md["verts"]) > 0 and len(md["faces"]) > 0
    zset = {round(v[2], 6) for v in md["verts"]}
    for want in (0.0, 0.04, 0.16):
        assert want in zset, f"band level {want} missing: {sorted(zset)[:8]}"
    assert round(-FOUNDATION, 6) in zset, "skirt bottom missing"
    # crown: centre stations at mid-length lifted by exactly 0.02*half
    centre = [v for v in md["verts"]
              if abs(v[1]) < 1e-9 and abs(v[0] - 48.0) < 1e-6]
    assert centre and all(abs(v[2] - 0.02 * 4.0) < 1e-9 for v in centre), \
        "crown != 0.02*half at centre"
    # crown is 0 at kerbs (mid-span edge verts stay at base elevation)
    kerb = [v for v in md["verts"]
            if abs(abs(v[1]) - 4.0) < 1e-9 and 10.0 < v[0] < 90.0]
    assert kerb and all(abs(v[2]) < 1e-9 for v in kerb), \
        "kerb seam moved by crown"
    # UV v monotonic along the first carriageway strip
    n_st = len(pts)
    vlo = [min(c[1] for c in uv) for uv in md["uvs"][:n_st - 1]]
    assert all(vlo[i + 1] > vlo[i] for i in range(len(vlo) - 1)), \
        "UV v not monotonic"
    have = set(md["mats"])
    assert {"asphalt", "curb", "grass", "sidewalk", "concrete"} <= have, have
    print(f"residential: {len(md['verts'])} verts {len(md['faces'])} faces "
          f"mats={sorted(have)}")

    # --- 2. dashed centre marking count -----------------------------------
    mm = markings(seg)
    check(mm, "residential markings")
    want_dashes = math.floor((100.0 - DASH_FIRST) / DASH_STEP) + 1
    assert runs(mm) == want_dashes == 11, (runs(mm), want_dashes)
    assert set(mm["mats"]) == {"marking_white"}
    mz = [v[2] for v in mm["verts"]]
    assert min(mz) >= Y_MARK - 1e-9 and max(mz) <= Y_MARK + 0.08 + 1e-9
    print(f"residential markings: {runs(mm)} dashes (expected {want_dashes})")

    # --- 3. class rules ----------------------------------------------------
    # primary 10 m / 2 lanes: double-solid yellow centre + 2 white edge lines,
    # and (2 lanes two-way = 1 per direction) no interior lane separators
    pseg = mk(pts, cls="primary", width=10.0)
    pm = markings(pseg)
    check(pm, "primary markings")
    assert set(pm["mats"]) == {"marking_yellow", "marking_white"}
    assert runs(pm) == 4, runs(pm)
    assert lane_boundaries(pseg) == []
    sseg = mk(pts, cls="secondary", width=9.0)
    sm = markings(sseg)
    check(sm, "secondary markings")
    assert set(sm["mats"]) == {"marking_white"} and runs(sm) == 3, runs(sm)
    mseg = mk(pts, cls="motorway", width=12.0, lanes=3, oneway=True)
    mmk = markings(mseg)
    check(mmk, "motorway markings")
    # 2 edge lines + 2 dashed separators (k=1,2) x 11 dashes
    assert runs(mmk) == 2 + 2 * 11, runs(mmk)
    msw = sweep_road(mseg)
    check(msw, "motorway sweep")
    assert set(msw["mats"]) <= {"asphalt", "concrete"}, set(msw["mats"])
    svc = sweep_road(mk(pts, cls="service", width=5.0))
    check(svc, "service sweep")
    assert set(svc["mats"]) <= {"asphalt", "concrete"}
    cob = mk(pts, surface="cobble")
    csw = sweep_road(cob)
    check(csw, "cobble sweep")
    assert "paver" in csw["mats"] and "grass" not in csw["mats"]
    assert "sidewalk" in csw["mats"]  # §2 cobble keeps a 1.5 m footpath
    assert not markings(cob)["faces"], "cobble must have no markings"
    print(f"class rules ok (motorway runs={runs(mmk)}, "
          f"cobble mats={sorted(set(csw['mats']))})")

    # --- 4. curved quarter circle: no NaN, no degenerate faces ------------
    cpts = [(40.0 * math.cos(math.radians(a)), 40.0 * math.sin(math.radians(a)))
            for a in range(0, 91, 3)]
    cseg = mk(cpts, cls="secondary", width=7.0)
    cmd = sweep_road(cseg)
    check(cmd, "curved sweep")
    tiny = sum(1 for f in cmd["faces"] if face_area(cmd["verts"], f) < 1e-4)
    assert tiny / len(cmd["faces"]) <= 0.01, \
        f"{tiny}/{len(cmd['faces'])} near-zero faces"
    cm = markings(cseg)
    check(cm, "curved markings")
    assert cm["faces"]
    # superelevation banked the mid-span cross-section (curvature 1/40 > 0.02)
    mid_edge_z = [v[2] for v in cmd["verts"]
                  if abs(math.hypot(v[0], v[1]) - 43.5) < 0.6
                  and abs(math.atan2(v[1], v[0]) - math.radians(45)) < 0.02]
    assert mid_edge_z and max(mid_edge_z) > 0.05, "no superelevation on curve"
    print(f"curved: {len(cmd['faces'])} faces, degenerate={tiny}, "
          f"outer-edge bank max z={max(mid_edge_z):.3f}")

    # --- 5. bridge: parapets, slab, piers ----------------------------------
    bpts = [(float(x), 0.0) for x in range(0, 61, 5)]
    bseg = mk(bpts, elev=[8.0] * 13, cls="secondary", width=8.0, bridge=True)
    bmd = sweep_road(bseg)
    check(bmd, "bridge sweep")
    bz = [v[2] for v in bmd["verts"]]
    assert abs(max(bz) - (8.0 + PARAPET_H)) < 1e-9, \
        f"parapet top {max(bz)} != deck+1.05"
    assert abs(min(bz) - (8.0 - DECK_T)) < 1e-9, "slab underside missing"
    assert set(bmd["mats"]) <= {"asphalt", "concrete"}
    piers = bridge_piers(bseg, lambda x, y: 0.0)
    check(piers, "piers")
    assert piers["faces"], "expected 1 pier on a 60 m span"
    pz = [v[2] for v in piers["verts"]]
    assert abs(min(pz) - (-PIER_EMBED)) < 1e-9      # ground(0) - 1
    assert abs(max(pz) - (8.0 - DECK_T)) < 1e-9    # deck - 0.7
    assert set(piers["mats"]) == {"concrete"}
    none = bridge_piers(bseg, lambda x, y: 6.0)     # clearance 2 m < 3.5 m
    assert not none["faces"], "piers must skip low clearance"
    assert not bridge_piers(mk(pts), lambda x, y: 0.0)["faces"], \
        "piers only for bridge segs"
    # A SHORT raised deck must still be held up by something (regression: a
    # 20 m span rounded to one pier bay and got no column at all).
    spts = [(float(x), 0.0) for x in range(0, 21, 5)]
    sh = bridge_piers(mk(spts, elev=[7.0] * 5, width=6.0, bridge=True),
                      lambda x, y: 0.0)
    assert sh["faces"], "a 20 m raised deck must get a pier"
    sx = [v[0] for f in sh["faces"] for v in (sh["verts"][i] for i in f)]
    assert 9.0 < sum(sx) / len(sx) < 11.0, "the column belongs at mid-span"
    print(f"bridge: max z={max(bz):.2f} (deck+{PARAPET_H}), "
          f"pier faces={len(piers['faces'])}")

    # bridge deck with absorbed footways: the pavements a roadmerge'd bridge
    # host inherits must appear INSIDE the parapets, not vanish (a bridge never
    # runs the framed-side branch that would otherwise build them).
    wseg = mk(bpts, elev=[8.0] * 13, cls="secondary", width=8.0, bridge=True)
    wseg["sidepaths"] = [{"side": 1, "width": 2.5}, {"side": -1, "width": 1.8}]
    wmd = sweep_road(wseg)
    check(wmd, "bridge sweep with footways")
    wz = [v[2] for v in wmd["verts"]]
    assert abs(max(wz) - (8.0 + CURB_H + PARAPET_H)) < 1e-9, \
        f"parapet must sit on the walkway: {max(wz)} != deck+{CURB_H}+{PARAPET_H}"
    assert "sidewalk" in wmd["mats"] and "curb" in wmd["mats"], \
        f"walkway surface missing: {sorted(set(wmd['mats']))}"
    # the structure widened by each walkway: outer faces at half+width per side
    lat = [v[1] for v in wmd["verts"]]          # straight along +X, so y = lateral
    assert abs(max(lat) - (4.0 + 2.5)) < 1e-6, f"left edge {max(lat)} != 6.5"
    assert abs(min(lat) - -(4.0 + 1.8)) < 1e-6, f"right edge {min(lat)} != -5.8"
    # asymmetric widths must not shift the carriageway itself
    assert abs(min(wz) - (8.0 - DECK_T)) < 1e-9, "slab underside missing"
    print(f"bridge+footways: deck {2 * 4.0} m + walks 2.5/1.8 -> "
          f"structure {max(lat) - min(lat):.1f} m, max z={max(wz):.2f}")

    # a LANDMARK span suppresses the extras (the stone mesh owns slab/fascia/
    # parapets) but must STILL get its pavements — the landmark mesh has none,
    # so suppressing them wholesale silently strips the deck's footways.
    lmd = sweep_road(wseg, {"bridge_extras": False})
    check(lmd, "landmark span sweep")
    assert "sidewalk" in lmd["mats"] and "curb" in lmd["mats"], \
        f"landmark deck lost its pavements: {sorted(set(lmd['mats']))}"
    lz = [v[2] for v in lmd["verts"]]
    assert abs(max(lz) - (8.0 + CURB_H)) < 1e-9, \
        f"no parapet expected, walkway is the top: {max(lz)}"
    # only the band end caps reach below the surface (cap_bot = deck - DECK_T);
    # the slab/fascia/parapet the landmark mesh owns are all absent, so the
    # sweep is strictly lighter than the full-extras one
    assert abs(min(lz) - (8.0 - DECK_T)) < 1e-9, min(lz)
    assert len(lmd["faces"]) < len(wmd["faces"]), \
        f"extras not suppressed: {len(lmd['faces'])} vs {len(wmd['faces'])}"
    print(f"landmark span: pavements kept, parapet/slab suppressed "
          f"({len(lmd['faces'])} faces vs {len(wmd['faces'])}, max z={max(lz):.2f})")

    # --- 6. internal / degenerate segs emit nothing ------------------------
    iseg = mk(pts, internal=True)
    assert not sweep_road(iseg)["faces"] and not markings(iseg)["faces"]
    assert not sweep_road(mk([(0.0, 0.0)]))["faces"]

    # --- 7. framed:false opt forces frameless ------------------------------
    ff = sweep_road(seg, {"framed": False})
    check(ff, "framed:false")
    assert set(ff["mats"]) <= {"asphalt", "concrete"}

    # --- 8. lane graph (v0.9) ----------------------------------------------
    # a 4-lane two-way arterial: centre + one dashed separator PER SIDE
    a4 = mk(pts, cls="secondary", width=14.0, lanes=4)
    assert lane_count(a4) == 4
    assert lane_boundaries(a4) == [-3.5, 3.5], lane_boundaries(a4)
    m4 = markings(a4)
    check(m4, "4-lane markings")
    # 2 edge lines + 1 solid centre + 2 dashed separators x 11 dashes
    assert runs(m4) == 2 + 1 + 2 * 11, runs(m4)
    # a 6-lane oneway divides the WHOLE width
    o6 = mk(pts, cls="trunk", width=18.0, lanes=6, oneway=True)
    assert lane_count(o6) == 6
    assert lane_boundaries(o6) == [-6.0, -3.0, 0.0, 3.0, 6.0], lane_boundaries(o6)
    assert not any(m == "marking_yellow" for m in markings(o6)["mats"]), \
        "oneway carriageways get no centre line"
    # bad OSM data: lanes=6 tagged on a 5 m residential street → clamped by room
    bad = mk(pts, cls="residential", width=5.0, lanes=6)
    assert lane_count(bad) == 1, lane_count(bad)
    assert lane_boundaries(bad) == []
    # untagged: derived from width
    unt = mk(pts, cls="secondary", width=13.6, lanes=0)
    assert lane_count(unt) == 4, lane_count(unt)
    # every boundary stays strictly inside the carriageway
    for s in (a4, o6, unt):
        h = s["width"] / 2.0
        assert all(-h < d < h for d in lane_boundaries(s)), s["width"]
    print(f"lane graph OK (4-lane two-way {lane_boundaries(a4)}, "
          f"6-lane oneway {len(lane_boundaries(o6))} separators)")

    print("ALL PROFILE TESTS PASSED")

    # ---- Phase 1: lawn taper / median side / cycle band -------------------------
    pts10 = [(float(x), 0.0) for x in range(0, 101, 10)]

    # lawn taper: junction at both ends → grass width 0 at mouths, full mid-block
    seg = mk(pts10)
    seg["j_start"], seg["j_end"] = 0, 1
    md = sweep_road(seg)
    check(md, "taper")
    grass_u = [(min(abs(u) for u, v in uv), max(abs(u) for u, v in uv), uv)
               for uv, m in zip(md["uvs"], md["mats"]) if m == "grass"]
    inner_edge = 8.0 / 2 + 0.05 + 0.40           # half + reveal + curbW
    full_outer = inner_edge + 1.6                # + residential lawn 1.6
    at_ends = [rec for rec in grass_u
               if any(v < 1e-6 or v > 99.9 for _u, _o, uvq in [rec]
                      for _uu, v in uvq)]
    assert at_ends, "no grass faces touch the ends"
    for lo, hi, uvq in at_ends:
        for u, v in uvq:
            if v < 1e-6 or v > 99.9:  # corners AT the mouth: lawn tapered to 0
                assert abs(abs(u) - inner_edge) < 0.05, (u, v)
    assert any(hi > full_outer - 0.05 for lo, hi, uvq in grass_u), \
        "lawn never reaches full width mid-block"
    print("taper OK (lawn 0 at junction mouths, full mid-block)")

    # median side: left (+1) renders curb-only — no grass/sidewalk with u > 0
    seg = mk(pts10)
    seg["median_side"] = 1
    md = sweep_road(seg)
    check(md, "median")
    for uv, m in zip(md["uvs"], md["mats"]):
        # top strips only: uv = (lateral, arc) so v spans the 100 m length;
        # walls carry (arc, z) and are exempt
        if m in ("grass", "sidewalk") and max(v for _u, v in uv) > 5.0:
            assert all(u < 0 for u, v in uv if abs(u) > 1e-6), (m, uv)
    print("median OK (no walk into the median side)")

    # cycle band: absorbed track on the right (-1) → asphalt beyond the curb
    seg = mk(pts10)
    seg["sidepaths"] = [{"side": -1, "kind": "cycleway", "width": 2.5}]
    md = sweep_road(seg)
    check(md, "cycle")
    beyond = [uv for uv, m in zip(md["uvs"], md["mats"])
              if m == "asphalt" and all(u <= -(inner_edge - 0.01) for u, v in uv)]
    assert beyond, "no cycle band emitted beyond the curb"
    print("cycle band OK (asphalt track inside the frame)")
    print("ALL PHASE-1 PROFILE TESTS PASSED")

    # ---- roads-v3 §2.5: approach markings ----------------------------------
    W = 7.0
    apts = [(float(x), 0.0) for x in range(0, 41, 4)]

    def bbox(md_, mat="marking_white"):
        """Lateral and arc extents of the painted faces, from their UVs."""
        us, vs = [], []
        for uv, m in zip(md_["uvs"], md_["mats"]):
            if m != mat:
                continue
            us += [c[0] for c in uv]
            vs += [c[1] for c in uv]
        return (min(us), max(us), min(vs), max(vs)) if us else None

    seg = mk(apts, cls="residential", width=W)
    seg["j_end"] = 3                       # a junction at the far end only
    am = approach_markings(seg)
    check(am, "approach")
    assert am["faces"], "a residential leg into a junction gets paint"
    ulo, uhi, vlo, vhi = bbox(am)
    # the zebra spans the carriageway to within the kerb clearance
    assert uhi - ulo >= W - 2 * ZEBRA_EDGE_CLEAR - ZEBRA_PITCH, (ulo, uhi)
    assert uhi <= W / 2.0 and ulo >= -W / 2.0, "paint stays on the carriageway"
    # ... and everything sits inside the last few metres before the mouth
    L = geom.arc_lengths(apts)[-1]
    assert vhi <= L - ZEBRA_SET_BACK + 1e-9 and vlo > L - 8.0, (vlo, vhi)
    # the far (junction-free) end has none
    assert vlo > 5.0, "no paint at the end without a junction"
    zebra_runs = runs(am)
    assert zebra_runs >= 6, zebra_runs      # >= 5 stripes + the stop bar

    # both ends into junctions -> paint at both ends, mirrored
    seg2 = mk(apts, cls="residential", width=W)
    seg2["j_start"], seg2["j_end"] = 1, 2
    am2 = approach_markings(seg2)
    _u0, _u1, v0, v1 = bbox(am2)
    assert v0 < ZEBRA_SET_BACK + ZEBRA_DEPTH + 1e-9 and v1 > L - 5.0

    # the stop bar covers the approach HALF (not a quarter), on the driving side
    bars = [uv for uv, m in zip(am["uvs"], am["mats"])
            if m == "marking_white"
            and max(c[1] for c in uv) - min(c[1] for c in uv) <= STOP_BAR_T + 1e-6]
    assert len(bars) == 1, len(bars)
    # end 1: the driver approaches along +travel, so their side is -lateral
    assert all(c[0] < 0.0 for c in bars[0]), bars[0]
    bu = [abs(c[0]) for c in bars[0]]
    assert min(bu) >= STOP_CENTRE_CLEAR - 1e-9
    assert abs(max(bu) - (W / 2.0 - STOP_KERB_CLEAR)) < 1e-9, max(bu)
    assert max(bu) - min(bu) > W / 4.0, "half the road, not a quarter"

    # a surveyed crossing record drives the style
    xing = {"center": (40.0, 0.0), "axis": (0.0, 1.0), "style": "plain",
            "span": 9.0, "width": 3.0}
    plain = approach_markings(seg, crossings=[xing])
    assert plain["faces"] and runs(plain) == 1, "plain crossing = stop bar only"
    xing_z = dict(xing, style="zebra")
    zebra = approach_markings(seg, crossings=[xing_z])
    assert runs(zebra) == zebra_runs
    along = {"center": (40.0, 0.0), "axis": (1.0, 0.0), "style": "zebra",
             "span": 9.0, "width": 3.0}
    assert runs(approach_markings(seg, crossings=[along])) == zebra_runs, \
        "a record running ALONG the leg is not this leg's crossing"

    # cobbles and short stubs stay unpainted; internal segs emit nothing
    cob = mk(apts, cls="residential", width=W, surface="cobble")
    cob["j_end"] = 1
    assert not approach_markings(cob)["faces"]
    short = mk([(0.0, 0.0), (3.0, 0.0)], cls="residential", width=W)
    short["j_end"] = 1
    assert not approach_markings(short)["faces"]
    isg = mk(apts, cls="residential", width=W, internal=True)
    isg["j_end"] = 1
    assert not approach_markings(isg)["faces"]
    print(f"approach markings OK (zebra spans {uhi - ulo:.1f} m of {W} m, "
          f"stop bar {max(bu) - min(bu):.1f} m on the driving side)")
