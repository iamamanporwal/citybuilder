"""Scene orchestrator — Graph v2 → Blender scene (the only geometry↔bpy bridge).

Pipeline: field → elevation solve → network → terrain → junctions → road sweeps
→ areas → buildings → landmarks → props/trees → cb_export scene data.
"""
import json
import math

import bpy
import mathutils

import os

from . import shopfronts
from . import (decals, elevation, geom, junction_kit, junctions, landmarks_gen,
               lighting, matlib, overpass, profile, props_gen, recognizer,
               roadnet, roadprep, roofs, terrain, texcache, vegetation)

ROOT_NAME = "CityBuilder"
SUBS = ("Ground", "Roads", "Junctions", "Areas", "Buildings", "Landmarks",
        "Props", "Trees", "Vegetation")

WATER_SURFACE_Z = -1.2

# ---- surface hygiene (v0.8) --------------------------------------------------
# Everything below exists to stop two surfaces from occupying the same height.
# Coplanar geometry z-fights, and z-fighting is what reads as "the textures
# flicker" when the camera moves.
ROAD_SINK = 0.18       # conformed ground sits this far UNDER the carriageway.
                       # It used to conform to exactly the road elevation, and
                       # since the crown is 0 at the kerbs the terrain and the
                       # asphalt edge were the same plane. The road's own skirt
                       # runs to −0.35, so the sink stays hidden.
BUILDING_INSET = 0.02  # footprints pulled in so a party wall shared by two OSM
                       # buildings cannot render as two coplanar faces (F11)
# One flat inset does NOT separate a building:part from the outline it belongs
# to. OSM parts routinely reuse the outline's exact footprint for the lower
# storeys, and pulling BOTH in by the same 2 cm leaves them exactly where they
# started relative to each other — measured on Prague r=500, 1215 wall pairs sit
# under 1 mm apart, and unlike the 4 cm party walls those fight at EVERY
# distance, including five metres in front of the camera. A part therefore sits
# deeper than its outline...
PART_INSET = 0.05
# ...and every footprint takes a deterministic sub-centimetre nudge on top, so
# no two footprints can share a wall plane whatever their relationship: a
# duplicate outline, a part against another part, or a part against its own
# outline. Continuous rather than stepped, because N discrete buckets means a
# 1-in-N chance any given pair lands on the same one. Keyed on the OSM id so
# rebuilds are identical. Same idea AREA_LIFT_STEP uses for stacked areas.
# Deliberately SMALL. Its only job is to break exact ties; PART_INSET already
# does the heavy separation. At 24 mm it pushed party-wall gaps to 4-9 cm, and a
# full-height 9 cm slot between two terraced buildings is something you can SEE
# from the street — trading an invisible defect for a visible one.
INSET_JITTER = 0.008
MIN_FOOTPRINT_M2 = 0.5  # an inset that eats the whole ring is backed off
BASE_SINK_MAX = 3.0     # deepest a wall follows its own falling ground
PLAZA_H = 0.10         # paving stands this far above the ground it covers,
                       # everywhere, because it is DRAPED. Deliberately NOT a
                       # kerb height: a road's own footway top is exactly
                       # profile.CURB_H (0.16) above its carriageway, so 0.14
                       # put the two surfaces 2 cm apart wherever a square met a
                       # street — inside the 3 cm the depth buffer cannot
                       # resolve, i.e. flicker. 0.10 keeps 6 cm from the footway
                       # above and 10 cm from the carriageway below.
PLAZA_KERB_W = 0.4     # kerb stones banding the outer edge of a square
PLAZA_KERB_DROP = 0.45 # kerb face continues this far under the ground beside it
PLAZA_STEP = 2.5       # kerb stations (m): the edge follows the same relief
KERB_PROBE = 0.6       # how far past a kerb face to look for more paving
PLAZA_CUT_EDGE = 0.6   # a square's cut follows a street's kerb to this (m)
PLAZA_ROAD_CLEAR = 0.8  # ... and stops this far outside the street's frame
AREA_LIFT = {"grass": 0.05, "park": 0.07, "sand": 0.09, "forest": 0.11}
AREA_LIFT_DEFAULT = 0.05
AREA_LIFT_STEP = 0.006  # per-polygon nudge: overlapping same-kind areas (two
                        # parks over one another) would otherwise be coplanar
AREA_MAX_EDGE = 16.0    # draped areas refine to this so they follow terrain
AREA_ROUNDS = 3
AREA_FINE_EDGE = 1.5    # ... and to this along the kerb line when cutting
AREA_MASK_ROUNDS = 6
AREA_TRI_CAP = 24000    # runaway guard for one polygon
PAVE_MARGIN = 0.2       # slack added to the road footprint mask
AT_GRADE_CLEAR = 1.2    # a bridge deck within this of the ground IS the ground
VIEW_NEAR = 0.4         # near clip: 0.1 m destroys depth precision at city scale
# Classes a plaza polygon simply IS: in an old town the square and the footways
# crossing it are the same physical pavement, tagged twice. Drawing both stacks
# a raised slab on a ribbon. The ribbon loses (the export keeps the road).
PLAZA_ABSORBS = frozenset(("pedestrian", "footway", "path", "steps",
                           "living_street", "cycleway", "service"))

# ---- edge bevel (PLAN §7 item 0.3) -------------------------------------------
# Perfectly sharp 90° edges are the loudest "this is CG" tell at close range:
# real kerbs, walls and slabs all catch a highlight along their arris. A 3 mm
# bevel is invisible as geometry and completely changes how a kerb reads.
BEVEL_WIDTH = 0.003
BEVEL_ANGLE = 40.0     # degrees; only bevel genuine corners, not smooth strips
BEVEL_TARGETS = ("Roads", "Junctions", "Areas", "Buildings", "Piers",
                 "Structures")

AREA_MAT = {"water": "water", "park": "grass", "grass": "grass",
            "forest": "forest_floor", "sand": "sand", "plaza": "paver"}
SURFACE_EXPORT = {
    "motorway": "asphalt-new", "trunk": "asphalt-new", "primary": "asphalt-worn",
    "secondary": "asphalt-worn", "tertiary": "asphalt-worn", "residential": "asphalt-worn",
    "unclassified": "asphalt-worn", "living_street": "pavers", "pedestrian": "pavers",
    "service": "asphalt-worn", "footway": "pavers", "cycleway": "asphalt-new",
}


# ---- footprint inset ---------------------------------------------------------
# THE single source of truth for how far a building's ring is pulled in. The
# wall mesh and the shopfront planner both inset the same footprint, and if they
# disagree by so much as a millimetre every shopfront in the city stands off its
# own facade. Never inset a building ring anywhere else.

def building_inset(b):
    """Metres this footprint is pulled in before its walls are built."""
    d = BUILDING_INSET + (PART_INSET if b.get("part") else 0.0)
    key = b.get("id")
    try:
        j = geom.hash01(int(key) & 0xFFFFFF)
    except (TypeError, ValueError):
        j = geom.hash01s(str(key))
    return d + j * INSET_JITTER


def inset_ring(b):
    """The footprint as it will actually be built, or None if it cannot be.

    Backs the inset off rather than failing outright: a 7 cm pull-in can invert
    a one-metre light-well, and a collapsed ring would drop the whole building.
    """
    ring = b.get("ring") or ()
    if len(ring) < 3:
        return None
    d = building_inset(b)
    for scale in (1.0, 0.5, 0.25, 0.0):
        try:
            r = ring if scale == 0.0 else geom.offset_ring(ring, -d * scale)
        except Exception:
            continue
        if len(r) >= 3 and abs(geom.ring_area_m2(r)) >= MIN_FOOTPRINT_M2:
            return r
    return None


# ---- collections / clear -----------------------------------------------------

def clear_city(context):
    root = bpy.data.collections.get(ROOT_NAME)
    if not root:
        return

    def wipe(coll):
        for child in list(coll.children):
            wipe(child)
        for obj in list(coll.objects):
            mesh = obj.data if obj.type == "MESH" else None
            bpy.data.objects.remove(obj, do_unlink=True)
            if mesh and mesh.users == 0:
                bpy.data.meshes.remove(mesh)
        bpy.data.collections.remove(coll)

    wipe(root)


def ensure_collections(context):
    root = bpy.data.collections.get(ROOT_NAME)
    if not root:
        root = bpy.data.collections.new(ROOT_NAME)
        context.scene.collection.children.link(root)
    subs = {}
    for name in SUBS:
        coll = bpy.data.collections.get(f"{ROOT_NAME} {name}")
        if not coll:
            coll = bpy.data.collections.new(f"{ROOT_NAME} {name}")
            root.children.link(coll)
        subs[name] = coll
    return subs


# ---- MeshData → bpy ----------------------------------------------------------

SIGN_CAP = 380          # most lettered signs to emit, widest frontages first


def _shop_lettering(units, buildings, base_of, coll):
    """Real shop NAMES from OSM, as 3D lettering on the widest fascias.

    Bounded on purpose: every named unit would be ~1380 font-curve conversions
    per build, and a 4 m fascia cannot hold 20 characters legibly anyway. Widest
    frontages win, which are also the ones a player reads. Returns the count.
    """
    cands = []
    for u in units:
        body = shopfronts.sign_text(u.get("name"))
        if not body:
            continue
        w = u["t1"] - u["t0"]
        if w < shopfronts.SIGN_MIN_W:
            continue
        cands.append((w, body, u))
    # widest first, then a stable tiebreak so rebuilds are identical
    cands.sort(key=lambda c: (-c[0], c[1], c[2]["bld"], c[2]["edge"], c[2]["t0"]))
    cands = cands[:SIGN_CAP]
    if not cands:
        return 0

    merged = geom.new_meshdata()
    merged["uvs"] = []
    scene_coll = bpy.context.collection
    dg = bpy.context.evaluated_depsgraph_get()
    made = 0
    for w, body, u in cands:
        an = shopfronts.sign_anchor(u, buildings, base_of(u["bld"]))
        if an is None:
            continue
        cu = bpy.data.curves.new("cb_sign", "FONT")
        cu.body = body
        cu.size = an["cap"]
        cu.align_x = "CENTER"
        cu.align_y = "CENTER"
        # Flat lettering at the coarsest curve resolution. Extruded text at the
        # default resolution measured 2850 faces PER SIGN — about a million for a
        # city — and none of that depth is visible on a painted fascia anyway.
        cu.extrude = 0.0
        cu.resolution_u = 1
        cu.offset = 0.0
        ob = bpy.data.objects.new("cb_sign", cu)
        scene_coll.objects.link(ob)
        try:
            # place it on the fascia: +X along the frontage, +Z up, facing out
            t, n = an["t"], an["n"]
            ob.matrix_world = mathutils.Matrix((
                (t[0], 0.0, n[0], an["pos"][0]),
                (t[1], 0.0, n[1], an["pos"][1]),
                (0.0, 1.0, 0.0, an["pos"][2]),
                (0.0, 0.0, 0.0, 1.0)))
            dg.update()
            me = bpy.data.meshes.new_from_object(ob.evaluated_get(dg))
        except Exception:
            bpy.data.objects.remove(ob, do_unlink=True)
            continue
        if me is None or not me.polygons:
            bpy.data.objects.remove(ob, do_unlink=True)
            if me is not None:
                bpy.data.meshes.remove(me)
            continue
        # squeeze over-wide lettering to fit inside the fascia
        xs = [v.co.x for v in me.vertices]
        avail = w - 0.5
        sx = min(1.0, avail / max(1e-6, max(xs) - min(xs)))
        base = len(merged["verts"])
        mw = ob.matrix_world
        for v in me.vertices:
            p = mw @ mathutils.Vector((v.co.x * sx, v.co.y, v.co.z))
            merged["verts"].append((p.x, p.y, p.z))
        for poly in me.polygons:
            merged["faces"].append([base + i for i in poly.vertices])
            merged["mats"].append("sign_white")
            merged["uvs"].append(None)
        bpy.data.objects.remove(ob, do_unlink=True)
        bpy.data.meshes.remove(me)
        made += 1
    if merged["faces"]:
        meshdata_to_object("Shop Signs", merged, coll)
    return made


def meshdata_to_object(name, md, coll):
    """Realise a MeshData dict as a mesh object with material slots, UVs, attrs."""
    if not md or not md["faces"]:
        return None
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(md["verts"], [], md["faces"])
    mesh.update()

    # material slots — one per unique key, faces indexed
    keys = []
    key_index = {}
    for k in md["mats"]:
        if k not in key_index:
            key_index[k] = len(keys)
            keys.append(k)
    for k in keys:
        mesh.materials.append(matlib.get(k))
    if len(mesh.polygons) == len(md["mats"]):
        mesh.polygons.foreach_set("material_index", [key_index[k] for k in md["mats"]])

    # UVs (per-face per-corner; None faces → zeros)
    uvs = md.get("uvs")
    if uvs is not None and len(uvs) == len(md["faces"]):
        layer = mesh.uv_layers.new(name="UVMap")
        flat = []
        for fi, poly in enumerate(mesh.polygons):
            fuv = uvs[fi]
            n = poly.loop_total
            if fuv and len(fuv) == n:
                for u, v in fuv:
                    flat.extend((u, v))
            else:
                flat.extend([0.0] * (2 * n))
        layer.data.foreach_set("uv", flat)

    # per-face float attributes
    for aname, values in (md.get("attrs") or {}).items():
        if len(values) == len(mesh.polygons):
            attr = mesh.attributes.new(name=aname, type="FLOAT", domain="FACE")
            attr.data.foreach_set("value", [float(v) for v in values])

    mesh.validate()
    # smooth shading with sharp creases: flat-shaded crown facets Fresnel-mirror
    # the sky at grazing angles (navy stripes on roads); smoothing interpolates
    # normals while >30° edges (curbs, walls) stay crisp
    mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))
    try:
        mesh.set_sharp_from_angle(angle=math.radians(30))
    except AttributeError:
        pass  # pre-4.1 fallback: flat shading
    obj = bpy.data.objects.new(name, mesh)
    coll.objects.link(obj)
    return obj


# ---- small local generators ---------------------------------------------------

def plaza_index(areas):
    """(x, y) -> True inside a plaza / pedestrian-area polygon."""
    grid = geom.SpatialGrid(cell=48.0)
    n = 0
    for a in areas:
        if a.get("kind") != "plaza" or len(a.get("ring") or ()) < 3:
            continue
        ring = a["ring"]
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        grid.insert(min(xs), min(ys), max(xs), max(ys),
                    (ring, a.get("holes") or ()))
        n += 1
    if not n:
        return lambda x, y: False

    def inside(x, y):
        for ring, holes in grid.query(x, y):
            if (vegetation._in_ring((x, y), ring)
                    and not any(vegetation._in_ring((x, y), h) for h in holes)):
                return True
        return False

    return inside


DRAPED_KINDS = ("plaza", "park", "grass", "forest", "sand")


def draped_cover(areas, kinds=DRAPED_KINDS):
    """(x, y) -> (m2, index) of the SMALLEST draped polygon covering the point,
    or (inf, -1) if none does.

    Two ground polygons over one spot is the norm in OSM: a garden inside a
    square, a square inside a park, a pedestrian street tagged twice as both.
    Draped within centimetres of each other they z-fight, so exactly ONE has to
    win — and the smaller polygon is the more specific feature, so it does (ties
    broken by index, so the choice is deterministic). Every draped pass asks
    this same question, which is what makes the answer consistent without
    anyone having to track the order things are built in.
    """
    grid = geom.SpatialGrid(cell=48.0)
    n = 0
    for i, a in enumerate(areas):
        if a.get("kind") not in kinds:
            continue
        ring = a.get("ring") or ()
        if len(ring) < 3:
            continue
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        grid.insert(min(xs), min(ys), max(xs), max(ys),
                    ((abs(geom.ring_area_m2(ring)), i), ring,
                     a.get("holes") or ()))
        n += 1
    if not n:
        return lambda x, y: (float("inf"), -1)

    def cover(x, y):
        best = (float("inf"), -1)
        for key, ring, holes in grid.query(x, y):
            if key >= best:
                continue
            if (vegetation._in_ring((x, y), ring)
                    and not any(vegetation._in_ring((x, y), h) for h in holes)):
                best = key
        return best

    return cover


def _absorbed_by_plaza(pts, in_plaza):
    """Is this whole centreline inside a plaza? (start, middle and end tested)"""
    if len(pts) < 2:
        return False
    probes = (pts[0], pts[len(pts) // 2], pts[-1])
    return all(in_plaza(p[0], p[1]) for p in probes)


def _at_grade_runs(seg, ground_of, clear=AT_GRADE_CLEAR):
    """The stretches of a bridge segment whose deck is riding the ground.

    Bridges are kept out of terrain conforming and out of the pavement mask
    because the ground under a deck is real ground — true where the deck is in
    the air, wrong where it lies on the ground, and both happen on one span:
    every real bridge ramps down to grade at its abutments, and a short
    `bridge=yes` way (a culvert slab, a courtyard ramp) never leaves the ground
    at all (see elevation.MIN_LIFT_SPAN_M). Left unconformed, natural relief
    pokes straight up through those stretches of carriageway.

    Returns [(pts, elev)] runs of >= 2 consecutive stations within `clear` of
    the natural ground, so only the genuinely raised part is skipped.
    """
    pts = seg.get("pts") or []
    elev = seg.get("elev") or []
    if len(pts) < 2 or len(elev) != len(pts):
        return []
    runs = []
    cur_p, cur_e = [], []
    for p, e in zip(pts, elev):
        if e - float(ground_of(p[0], p[1])) <= clear:
            cur_p.append(p)
            cur_e.append(e)
            continue
        if len(cur_p) >= 2:
            runs.append((cur_p, cur_e))
        cur_p, cur_e = [], []
    if len(cur_p) >= 2:
        runs.append((cur_p, cur_e))
    return runs


def pavement_mask(segs, juncs, framed=True, margin=PAVE_MARGIN, at_grade=()):
    """(x, y) -> True under finished road surface: carriageway + reveal + curb
    + verge + footpath for every ribbon, plus each junction pad and its corner
    bands. A raised bridge deck is excluded — the ground below it is real
    ground — but the stretches where a deck rides the ground are included, via
    `at_grade` [(seg, pts)] from _at_grade_runs.

    Two things use it. Draped areas get cut out of it (OSM parks and greens
    routinely run to the road centreline, and lifted a few cm over the
    conformed ground they rendered as grass lying on the carriageway), and the
    verge planner rejects against it (tufts sat on the sidewalk, base on the
    terrain 16 cm below, so blades grew through the slabs).
    """
    grid = geom.SpatialGrid(cell=24.0)
    n = 0
    ribbons = [(s, s.get("pts") or ()) for s in segs if not s.get("bridge")]
    ribbons += list(at_grade)
    for s, pts in ribbons:
        if len(pts) < 2:
            continue
        r = margin + profile.frame_half(
            s["width"], s.get("cls"), s.get("surface"), framed=framed,
            bridge=False, at_junction=False)
        for i in range(len(pts) - 1):
            grid.insert_segment(pts[i], pts[i + 1], (pts[i], pts[i + 1], r),
                                pad=r)
            n += 1
    # A pad is a STAR of arm mouths, so mask it as one: centre-to-mouth
    # corridors at each arm's own frame width, plus a core disc. It used to be a
    # single disc out to the pad's furthest corner — on a consolidated junction
    # with 20 m arms that is a 20 m circle of "pavement" where a few metres of
    # pad exist, which cut craters of bare ground out of everything draped
    # nearby (greenery, and now the paving of a square).
    for j in juncs:
        c = tuple(j["center"])
        core = 0.0
        for a in j.get("arms") or ():
            r = margin + profile.frame_half(a["width"], a.get("cls"),
                                            framed=framed)
            grid.insert_segment(c, tuple(a["p"]), (c, tuple(a["p"]), r), pad=r)
            core = max(core, r)
            n += 1
        if core > 0.0:
            grid.insert_segment(c, c, (c, c, core), pad=core)
    if not n:
        return lambda x, y: False

    def masked(x, y):
        for a, b, r in grid.query(x, y):
            if geom.seg_point_dist((x, y), a, b)[0] <= r:
                return True
        return False

    return masked


def _subdivided_area(ring, holes, z_of, max_edge=AREA_MAX_EDGE,
                     rounds=AREA_ROUNDS, masked=None,
                     fine_edge=AREA_FINE_EDGE, mask_rounds=AREA_MASK_ROUNDS,
                     tri_cap=AREA_TRI_CAP):
    """Tessellate an area ring (+holes), refine it, drape it on the ground and
    (when `masked` is given) cut the road footprint out of it.

    Refinement is red-green: an edge splits only when it is too long for the
    draped mesh to follow the terrain, or when it straddles the pavement
    boundary. Neighbouring triangles share midpoints through one cache, so
    selective refinement stays crack-free (a plain "subdivide the ones I care
    about" pass leaves T-junctions, which show as hairline gaps). The cut then
    drops whole triangles by centroid, following the kerb to ~fine_edge.
    """
    verts2d, tris = geom.tessellate(ring, holes)
    verts = [[float(p[0]), float(p[1])] for p in verts2d]
    tris = [list(t) for t in tris]
    if not tris:
        return [], []
    mv = [bool(masked(v[0], v[1])) for v in verts] if masked else None
    mid_cache = {}

    def ekey(a, b):
        return (a, b) if a < b else (b, a)

    def midpoint(a, b):
        k = ekey(a, b)
        i = mid_cache.get(k)
        if i is None:
            i = len(verts)
            verts.append([(verts[a][0] + verts[b][0]) / 2.0,
                          (verts[a][1] + verts[b][1]) / 2.0])
            if mv is not None:
                mv.append(bool(masked(verts[i][0], verts[i][1])))
            mid_cache[k] = i
        return i

    for rnd in range(max(rounds, mask_rounds if masked else 0)):
        if len(tris) >= tri_cap:
            break
        marks = {}
        for t in tris:
            for i in range(3):
                a, b = t[i], t[(i + 1) % 3]
                k = ekey(a, b)
                if k in marks:
                    continue
                ln = math.hypot(verts[a][0] - verts[b][0],
                                verts[a][1] - verts[b][1])
                hit = rnd < rounds and ln > max_edge
                if not hit and mv is not None and ln > fine_edge:
                    mx = (verts[a][0] + verts[b][0]) / 2.0
                    my = (verts[a][1] + verts[b][1]) / 2.0
                    hit = mv[a] != mv[b] or bool(masked(mx, my)) != mv[a]
                marks[k] = hit
        if not any(marks.values()):
            break
        new_tris = []
        for t in tris:
            a, b, c = t
            e = [marks[ekey(a, b)], marks[ekey(b, c)], marks[ekey(c, a)]]
            hits = sum(e)
            if hits == 0:
                new_tris.append(t)
            elif hits == 3:
                ab, bc, ca = midpoint(a, b), midpoint(b, c), midpoint(c, a)
                new_tris += [[a, ab, ca], [ab, b, bc], [ca, bc, c], [ab, bc, ca]]
            elif hits == 2:
                while e[2]:              # rotate so the UNmarked edge is c→a
                    a, b, c = b, c, a
                    e = e[1:] + e[:1]
                ab, bc = midpoint(a, b), midpoint(b, c)
                new_tris += [[a, ab, bc], [ab, b, bc], [a, bc, c]]
            else:
                while not e[0]:          # rotate so the marked edge is a→b
                    a, b, c = b, c, a
                    e = e[1:] + e[:1]
                ab = midpoint(a, b)
                new_tris += [[a, ab, c], [ab, b, c]]
        tris = new_tris

    if masked:
        tris = [t for t in tris if not masked(
            (verts[t[0]][0] + verts[t[1]][0] + verts[t[2]][0]) / 3.0,
            (verts[t[0]][1] + verts[t[1]][1] + verts[t[2]][1]) / 3.0)]

    remap = {}
    out_tris = [[remap.setdefault(i, len(remap)) for i in t] for t in tris]
    verts3 = [None] * len(remap)
    for old, new in remap.items():
        x, y = verts[old]
        verts3[new] = (x, y, z_of(x, y))
    return verts3, out_tris


def _append_tris(md, verts3, tris, mat, uv=True):
    """Append draped triangles carrying planar XY UVs in WORLD METRES.

    Metres are the convention everywhere in this build (matlib divides UVs by
    each material's real texture size), and a ground surface has no other
    sensible parametrisation. Without UVs a UV-mapped material samples a single
    texel and renders as flat colour — the reason a plaza used to read as a
    featureless brown slab while the cobbles beside it were sharp.
    """
    if not tris:
        return
    if md["uvs"] is None:
        md["uvs"] = [None] * len(md["faces"])
    base = len(md["verts"])
    md["verts"].extend(verts3)
    for t in tris:
        md["faces"].append([base + t[0], base + t[1], base + t[2]])
        md["mats"].append(mat)
        md["uvs"].append([(verts3[i][0], verts3[i][1]) for i in t]
                         if uv else None)


def _plaza_kerb(md, ring, holes, top_of, ground_of, drop=PLAZA_KERB_DROP,
                step=PLAZA_STEP, skip=None, gone=None):
    """The visible edge of a square: a kerb face around its whole perimeter.

    Runs from the paving surface down to `drop` BELOW the ground beside it, so
    the pavement can never be seen to end in a paper-thin sheet and no gap can
    open where the terrain falls away from the polygon. Stationed every `step`
    metres so the edge follows the same relief the paving does, and UV'd in
    metres (u along the kerb, v = height) so the stone resolves.

    `skip(x, y)` suppresses a kerb where the ground just outside is more paving
    at the same height — two OSM squares that abut would otherwise each raise a
    kerb along the shared line, two coplanar faces back to back (z-fighting)
    and a kerb standing in the middle of what is really one continuous surface.
    `gone(x, y)` suppresses it where the paving just INSIDE was cut away (a
    street running along the rim), so no kerb is left standing on its own.
    """
    if md["uvs"] is None:
        md["uvs"] = [None] * len(md["faces"])
    loops = []
    outer = geom.dedupe_ring(ring)
    if len(outer) >= 3:      # outer ring CCW: face order below then points out
        loops.append(outer if geom.ring_area_signed(outer) >= 0
                     else list(reversed(outer)))
    for h in holes or ():    # ... and hole rings CW, so they face the void too
        h = geom.dedupe_ring(h)
        if len(h) >= 3:
            loops.append(list(reversed(h)) if geom.ring_area_signed(h) > 0 else h)
    for loop in loops:
        pts, _extra = geom.densify_polyline(list(loop) + [loop[0]], step)
        n = len(pts) - 1     # the closing point repeats pts[0]
        if n < 3:
            continue
        base = len(md["verts"])
        for x, y in pts[:n]:
            md["verts"].append((x, y, float(ground_of(x, y)) - drop))
        for x, y in pts[:n]:
            md["verts"].append((x, y, float(top_of(x, y))))
        u = 0.0
        for i in range(n):
            j = (i + 1) % n
            seg = math.hypot(pts[j][0] - pts[i][0], pts[j][1] - pts[i][1])
            if (skip is not None or gone is not None) and seg > 1e-9:
                # probe either side of the face, along its own outward normal
                mx = (pts[i][0] + pts[j][0]) / 2.0
                my = (pts[i][1] + pts[j][1]) / 2.0
                nx = (pts[j][1] - pts[i][1]) / seg
                ny = -(pts[j][0] - pts[i][0]) / seg
                out = (mx + nx * KERB_PROBE, my + ny * KERB_PROBE)
                inn = (mx - nx * KERB_PROBE, my - ny * KERB_PROBE)
                if ((skip is not None and skip(*out))
                        or (gone is not None and gone(*inn))):
                    u += seg
                    continue
            md["faces"].append([base + i, base + j, base + n + j, base + n + i])
            md["mats"].append("curb")
            zb0, zb1 = md["verts"][base + i][2], md["verts"][base + j][2]
            zt0, zt1 = md["verts"][base + n + i][2], md["verts"][base + n + j][2]
            md["uvs"].append([(u, zb0), (u + seg, zb1),
                              (u + seg, zt1), (u, zt0)])
            u += seg


def _rail_meshdata(rails, field):
    """Simple but effective rail lines: ballast ribbon + two steel strips."""
    md = geom.new_meshdata()

    def strip(pts, offset, half_w, z_off, mat):
        left = geom.offset_polyline(pts, offset + half_w)
        right = geom.offset_polyline(pts, offset - half_w)
        base = len(md["verts"])
        n = len(pts)
        for i in range(n):
            z = field.sample(pts[i][0], pts[i][1]) + z_off
            md["verts"].append((left[i][0], left[i][1], z))
            md["verts"].append((right[i][0], right[i][1], z))
        for i in range(n - 1):
            l0, r0 = base + 2 * i, base + 2 * i + 1
            l1, r1 = base + 2 * i + 2, base + 2 * i + 3
            md["faces"].append([l0, r0, r1, l1])
            md["mats"].append(mat)

    for r in rails:
        pts, _ = geom.densify_polyline(r["pts"], 12.0)
        if len(pts) < 2:
            continue
        strip(pts, 0.0, 1.5, 0.065, "gravel")
        for side in (-0.7175, 0.7175):
            strip(pts, side, 0.035, 0.18, "metal")
    if md["uvs"] is None:
        md["uvs"] = [None] * len(md["faces"])
    return md


def _pier_prism(md, ring):
    """Concrete pier for an over-water building: cap at grade 0, skirt to −3."""
    geom.add_prism(md, ring, -3.0, 0.0, "concrete", mat_top="concrete")


def _part_covered_outlines(buildings):
    """building:part assembly: outline buildings whose footprint is ≥ 55%
    covered by parts (centroid-in-outline test) are suppressed — the parts
    render the mass. Returns the set of outline ids to skip."""
    parts = [b for b in buildings if b.get("part")]
    if not parts:
        return set()
    skip = set()
    for outline in buildings:
        if outline.get("part"):
            continue
        o_ring = outline["ring"]
        o_area = geom.ring_area_m2(o_ring)
        if o_area < 4:
            continue
        covered = 0.0
        for p in parts:
            cx = sum(q[0] for q in p["ring"]) / len(p["ring"])
            cy = sum(q[1] for q in p["ring"]) / len(p["ring"])
            if vegetation._in_ring((cx, cy), o_ring):
                covered += geom.ring_area_m2(p["ring"])
        if covered >= 0.55 * o_area:
            skip.add(id(outline))
    return skip


def _water_fraction(ring, water_areas):
    if not water_areas:
        return 0.0

    def inside(p, rec):
        def in_ring(pt, r):
            x, y = pt
            c = False
            for i in range(len(r)):
                x1, y1 = r[i]
                x2, y2 = r[(i + 1) % len(r)]
                if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-12) + x1:
                    c = not c
            return c
        return in_ring(p, rec["ring"]) and not any(in_ring(p, h) for h in rec.get("holes", []))

    hits = sum(1 for v in ring if any(inside(v, w) for w in water_areas))
    return hits / max(1, len(ring))


# ---- photo textures -------------------------------------------------------------

def texture_cache_dir():
    """Persistent per-user texture cache: the extension user dir when installed,
    ~/.cache fallback when running from source (headless tests)."""
    try:
        return bpy.utils.extension_path_user(__package__, path="textures", create=True)
    except Exception:
        d = os.path.expanduser("~/.cache/citybuilder_osm/textures")
        os.makedirs(d, exist_ok=True)
        return d


def prepare_textures(enabled, quality="med", progress=None):
    """Fetch/load the photo-PBR set and arm matlib. Never raises; empty maps =
    procedural fallback (fully offline)."""
    if not enabled:
        matlib.set_textures({})
        return 0
    res = "1K" if str(quality).lower().startswith("l") else "2K"
    try:
        maps = texcache.ensure(texture_cache_dir(), res=res, progress=progress)
    except Exception as e:
        print(f"[citybuilder] texture pipeline failed ({e}) — procedural fallback")
        maps = {}
    matlib.set_textures(maps)
    return len(maps)


def add_edge_bevel(obj, width=BEVEL_WIDTH, angle=BEVEL_ANGLE):
    """Attach a clamped angle-limited Bevel modifier. Non-destructive, so an
    artist can dial it or drop it; harmless if the modifier type is missing."""
    if obj is None or obj.type != "MESH":
        return None
    try:
        m = obj.modifiers.new("CB Bevel", "BEVEL")
    except (RuntimeError, TypeError):
        return None
    m.width = width
    m.segments = 1
    m.limit_method = "ANGLE"
    m.angle_limit = math.radians(angle)
    m.use_clamp_overlap = True      # thin strips (markings, decals) stay intact
    try:
        m.harden_normals = False    # merged city meshes have no custom normals
        m.miter_outer = "MITER_ARC"
    except (AttributeError, TypeError):
        pass
    return m


def setup_view_clipping(radius):
    """Widen every viewport/camera near plane and pull the far plane in.

    Depth precision is dominated by the near/far ratio. Blender's 0.1 m default
    near plane over a 2 km scene leaves ~15 cm of depth resolution at 500 m, so
    road markings (+5.5 cm), draped areas and the junction pad all start
    trading pixels with what is under them — the shimmer that reads as
    flickering textures. 0.4 m near costs nothing at street level (the driver
    camera is metres from anything) and buys ~4× the precision.
    """
    far = max(2000.0, float(radius) * 6.0)
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type == "VIEW_3D":
                    space.clip_start = VIEW_NEAR
                    space.clip_end = far
    for cam in bpy.data.cameras:
        cam.clip_start = VIEW_NEAR
        cam.clip_end = far


# ---- orchestrator --------------------------------------------------------------

def build_scene(context, graph, params, progress=None):
    """params: dict(radius, terrain_mode, quality, seed, do_buildings, do_props,
    do_landmarks, do_trees, separate_buildings, framed)."""
    def tick(pct, label):
        if progress:
            progress(pct, label)

    # arm the material library (photo PBR or procedural) BEFORE any mesh is
    # built — including the v0.9 look dials, which change the node graphs
    tick(2, "textures")
    look = matlib.set_look(wetness=params.get("wetness", 0.0),
                           macro=params.get("macro_variation", 1.0),
                           wear=params.get("road_wear", 1.0))
    n_tex = prepare_textures(params.get("photo_textures", True),
                             params.get("quality", "med"),
                             progress=lambda f, label: tick(2 + f * 3, label))
    counts_tex = n_tex

    subs = ensure_collections(context)
    counts = {"textured_keys": counts_tex}
    radius = params["radius"]

    # Road-graph pre-pass (roads-v3 §2.6, roadprep.py owns the order): crossings
    # become junction paint, refuge islands/aisles are dropped, parallel ways are
    # merged (duals clamped, cycle tracks banded, pavements absorbed), then every
    # way is CUT at the nodes where it really meets another — without that last
    # step an intersection inside a way is invisible to roadnet and renders as
    # one street's footpath laid across another.
    tick(4, "road graph")
    graph["roads"], graph["crossings"], prep = roadprep.prepare(graph["roads"])
    crossings = graph["crossings"]
    counts.update({k: prep[k] for k in
                   ("absorbed_paths", "dual_pairs", "crossings",
                    "sidewalks_absorbed", "sidewalk_orphans", "ways_split",
                    "parts_added")})

    # clip area rings to the scene rect — relations (rivers, big parks) drag
    # kilometres of out-of-scene geometry otherwise (app: clipRingToRect)
    ext = radius * 1.25
    clipped = []
    for a in graph["areas"]:
        ring = geom.clip_ring_to_rect(a["ring"], -ext, -ext, ext, ext)
        if len(ring) < 3:
            continue
        holes = [h for h in (geom.clip_ring_to_rect(h, -ext, -ext, ext, ext)
                             for h in a.get("holes", [])) if len(h) >= 3]
        clipped.append({**a, "ring": ring, "holes": holes})
    graph["areas"] = clipped
    water_areas = [a for a in graph["areas"] if a["kind"] == "water"]

    # 1. elevation field + corridor solve
    tick(5, "elevation field")
    field = elevation.build_field(
        params["terrain_mode"], radius, water_areas, seed=params.get("seed", 0),
        center_lat=graph["center"].get("lat"), center_lon=graph["center"].get("lon"))
    tick(12, "corridor solve")
    # water_areas: a bridgehead over water has nothing to land on, so it keeps
    # its deck up; anywhere else a dangling deck is brought down to the ground
    solve = elevation.solve(graph["roads"], field, water_areas=water_areas)
    tick(20, "road network")
    framed = params.get("framed", True)
    network = roadnet.build_network(graph["roads"], solve, framed=framed)
    segs = network["segments"]
    juncs = network["junctions"]
    counts["junctions"] = len(juncs)

    # 2. terrain (conformed ground, sunk under the pavement)
    tick(28, "terrain")
    corridors = [{"pts": s["pts"], "elev": s["elev"], "half": s["width"] / 2, "pave": 4.0}
                 for s in segs if not s["bridge"] and not s["internal"] and len(s["pts"]) >= 2]
    # a bridge is only "in the air" where it actually is: conform the ground to
    # the stretches whose deck rides it (abutment ramps, short at-grade spans)
    at_grade = []
    for s in segs:
        if not s["bridge"] or s["internal"]:
            continue
        for run_pts, run_elev in _at_grade_runs(s, field.sample):
            at_grade.append((s, run_pts))
            corridors.append({"pts": run_pts, "elev": run_elev,
                              "half": s["width"] / 2, "pave": 4.0})
    counts["bridge_at_grade_runs"] = len(at_grade)
    # junction pads are wider than any of their arms' corridors — flatten (and
    # sink) the ground under each one too, or the terrain grid pokes up through
    # the pad between the mouths
    for j in juncs:
        arms = j.get("arms") or ()
        if not arms:
            continue
        cx, cy = j["center"]
        reach = max(math.hypot(a["p"][0] - cx, a["p"][1] - cy) for a in arms)
        jz = min([float(j["z"])] + [float(a["z"]) for a in arms
                                    if a.get("z") is not None])
        corridors.append({"pts": [(cx, cy), (cx, cy)], "elev": [jz, jz],
                          "half": reach + 1.0, "pave": 2.0})
    ter_md = terrain.build_terrain(field, radius, corridors,
                                   params.get("quality", "med"), sink=ROAD_SINK)
    meshdata_to_object("Terrain", ter_md, subs["Ground"])
    # The ground as the CAMERA sees it: the grid that was just built, not the
    # continuous field it was sampled from. Beside a road corridor the two
    # differ by decimetres at low quality, which is enough for a draped surface
    # to hover over the visible ground here and sink into it there. Everything
    # that must lie ON the ground rides this.
    mesh_z = terrain.make_mesh_sampler(ter_md, radius, params.get("quality", "med"))
    # ground height as the conformed FIELD sees it (sink included)
    conformed_z = terrain.make_conform_sampler(field, corridors, sink=ROAD_SINK)
    # ... and the same field at PAVEMENT level (no sink), for solids that must
    # stand on the road surface rather than on the terrain beside it
    paved_z = terrain.make_conform_sampler(field, corridors)
    # footprint of everything paved: areas get cut out of it, verges rejected
    in_plaza = plaza_index(graph["areas"])

    # segments a plaza polygon already paves — see PLAZA_ABSORBS
    absorbed = {s["road_idx"] for s in segs
                if s["cls"] in PLAZA_ABSORBS
                and _absorbed_by_plaza(s["pts"], in_plaza)}
    counts["plaza_absorbed"] = len(absorbed)

    # Footprint of everything paved, built from the ribbons and pads that are
    # ACTUALLY DRAWN. An absorbed footway contributes no geometry, so counting
    # it as pavement lifted a square's paving to the height of a street that is
    # not there — half a metre of nothing under the stones.
    drawn_segs = [s for s in segs if s["road_idx"] not in absorbed]
    drawn_juncs = [j for j in juncs
                   if not (j.get("arms")
                           and all(a["seg_idx"] in absorbed for a in j["arms"]))]
    paved_at = pavement_mask(drawn_segs, drawn_juncs, framed=framed,
                             at_grade=at_grade)
    # A square's paving keeps a little further back than greenery does. A road
    # frame's outer edge is not flat: the footway drops off toward the terrain,
    # so a surface ending exactly at the frame line grazes it somewhere along
    # that fall — which is a z-fight, not a seam.
    paved_wide = pavement_mask(drawn_segs, drawn_juncs, framed=framed,
                               at_grade=at_grade, margin=PLAZA_ROAD_CLEAR)

    def surface_z(x, y):
        """Top of the finished surface at (x, y): the ground the camera sees, or
        the road surface where that is higher.

        Both terms are continuous — the road one blends back to the terrain over
        the conform's 14 m shoulder — so a sheet draped on this has no steps in
        it. Restricting the road term to the pavement footprint instead (so it
        only lifts where road geometry exists) sounds tighter and is worse: it
        puts a hard edge in the middle of the paving, and a 0.6 m cliff with no
        side face is far more visible than the gentle rise it replaced.
        """
        return max(mesh_z(x, y), paved_z(x, y))

    # 3. junction pads (skipped where every arm is plaza-paved already)
    tick(38, "junctions")
    jm = geom.new_meshdata()
    n_j = 0
    use_kit = params.get("junction_kit", True)
    fam_counts = {}
    for j in drawn_juncs:
        geom.merge_meshdata(jm, junctions.build_junction(j, kit=use_kit))
        fam = junction_kit.family_of(j)
        fam_counts[fam] = fam_counts.get(fam, 0) + 1
        n_j += 1
    counts["junction_families"] = " ".join(f"{k}:{v}" for k, v in
                                           sorted(fam_counts.items()))
    meshdata_to_object("Junctions", jm, subs["Junctions"])
    counts["junctions_drawn"] = n_j

    # 4. road sweeps + markings + surface decals + piers
    tick(48, "roads")
    road_md = geom.new_meshdata()
    mark_md = geom.new_meshdata()
    decal_md = geom.new_meshdata()
    do_decals = params.get("do_decals", True)
    n_swept = 0
    # Landmark spans are detected up front (step 7 builds them) because their
    # mesh already carries the slab, fascia, parapets and piers. Sweeping those
    # again here stacks a second set of concrete parapets inside the stone ones.
    # The crowned carriageway strips ARE still swept — markings ride that crown,
    # so dropping it would leave the paint floating above a flat landmark deck.
    landmark_spans = (landmarks_gen.detect(graph["roads"])
                      if params.get("do_landmarks", True) else [])
    landmark_road_idxs = {ri for lm in landmark_spans for ri in lm["road_idxs"]}
    for s in segs:
        if s["internal"] or len(s["pts"]) < 2:
            continue
        if s["road_idx"] in absorbed:
            continue  # the plaza slab IS this footway's surface
        road = graph["roads"][s["road_idx"]]
        if road.get("tunnel"):
            continue  # underground — never rendered (app parity)
        # thread the merge annotations into the SegDesc for the sweep
        s["sidepaths"] = road.get("sidepaths")
        s["median_side"] = road.get("median_side")
        is_landmark_span = s["road_idx"] in landmark_road_idxs
        road_md_i = profile.sweep_road(s, {"framed": framed,
                                          "bridge_extras": not is_landmark_span})
        geom.merge_meshdata(road_md, road_md_i)
        geom.merge_meshdata(mark_md, profile.markings(s))
        # stop bars + zebras belong on the approach, on the ribbon that knows its
        # own crowned graded surface — not inside the junction pad (§2.5)
        geom.merge_meshdata(mark_md, profile.approach_markings(s, crossings))
        if do_decals:
            geom.merge_meshdata(decal_md, decals.build_decals(s))
        if s["bridge"] and not is_landmark_span:
            # landmark spans carry their own piers + cutwaters
            geom.merge_meshdata(road_md, profile.bridge_piers(s, field.sample))
        n_swept += 1
    counts["roads"] = n_swept
    meshdata_to_object("Roads", road_md, subs["Roads"])
    meshdata_to_object("Markings", mark_md, subs["Roads"])
    # separate object: decals are unlit-flat detail that an artist will want to
    # hide, tweak or re-scatter without touching the carriageway itself
    meshdata_to_object("Road Decals", decal_md, subs["Roads"])
    counts["decals"] = len(decal_md["faces"])

    if graph.get("rails"):
        meshdata_to_object("Rails", _rail_meshdata(graph["rails"], field), subs["Roads"])

    # 5. areas (draped) + water
    tick(60, "areas")
    area_md = geom.new_meshdata()
    water_md = geom.new_meshdata()
    n_cut = 0

    # 5a. squares. Every draped polygon — square or greenery — is cut wherever a
    # SMALLER one covers it (see draped_cover), so overlapping ground polygons
    # produce one surface instead of two coplanar ones.
    cover = draped_cover(graph["areas"])
    # Refine draped surfaces to HALF the ground grid's cell. Their vertices sit
    # an exact lift above the ground, but between vertices a flat triangle
    # cannot follow a bend in the terrain: a 16 m paving triangle over a 10 m
    # ground cell let a ridge in the ground rise through the paving (13 coplanar
    # samples in the audit). Bracketing every ground vertex removes it.
    ground_edge = min(AREA_MAX_EDGE,
                      0.5 * terrain._cell_for(params.get("quality", "med")))
    n_laid = 0
    for ai, a in enumerate(graph["areas"]):
        if a["kind"] != "plaza" or len(a.get("ring") or ()) < 3:
            continue
        ring = a["ring"]
        holes = list(a.get("holes", []))
        me = (abs(geom.ring_area_m2(ring)), ai)

        def cut(x, y, _me=me):
            # A square yields to any street that is actually built across it.
            # It cannot simply cover one: a carriageway is crowned and banked,
            # so its finished surface rises up to ~0.2 m above the elevation the
            # paving reads, and the two then fight for pixels (the audit found
            # 79 coplanar samples and 630 within 5 cm where squares lay over
            # streets). Yielding also reads better — a square meets a street at
            # a kerb, it does not swallow it.
            return paved_wide(x, y) or cover(x, y) < _me

        def top_of(x, y):
            # One kerb above the ground the camera sees — nothing else. The
            # square yields to built streets (see `cut`), so it never has to
            # reach up to a carriageway, and riding the ground alone keeps the
            # sheet smooth: the road conform is only C0 where two corridors of
            # different heights meet, and a surface that followed it put a 0.7 m
            # cliff through the paving as soon as the triangles got small enough
            # to show it.
            return mesh_z(x, y) + PLAZA_H

        def kerb_foot(x, y):
            return min(mesh_z(x, y), conformed_z(x, y))

        try:
            # kerb stones round the edge, pavers inside — a real square changes
            # material at its rim, and the band is what makes the edge read as
            # an edge from street level
            band = None
            try:
                b = geom.offset_ring(ring, -PLAZA_KERB_W)
                if len(b) >= 3 and abs(geom.ring_area_m2(b)) >= MIN_FOOTPRINT_M2:
                    band = b
            except Exception:
                band = None          # concave sliver: plain paving is fine
            if band is not None:
                v_b, t_b = _subdivided_area(ring, [band] + holes, top_of,
                                            max_edge=ground_edge, masked=cut,
                                            fine_edge=PLAZA_CUT_EDGE)
                _append_tris(area_md, v_b, t_b, "curb")
            verts3, tris = _subdivided_area(band if band else ring, holes,
                                            top_of, max_edge=ground_edge,
                                            masked=cut,
                                            fine_edge=PLAZA_CUT_EDGE)
            _append_tris(area_md, verts3, tris, AREA_MAT.get("plaza", "paver"))
            # no kerb where the neighbour is another square's paving, and none
            # where the paving behind it was cut away for a street
            _plaza_kerb(area_md, ring, holes, top_of, kerb_foot,
                        skip=in_plaza, gone=cut)
        except Exception:
            continue                  # one bad ring never kills the build
        n_laid += 1
    counts["plazas_paved"] = n_laid

    for ai, a in enumerate(graph["areas"]):
        kind = a["kind"]
        try:
            if kind == "water":
                # water is a fixed level well under the road surface and rivers
                # legitimately run beneath bridges — never cut it
                verts3, tris = _subdivided_area(a["ring"], a.get("holes", []),
                                                lambda x, y: WATER_SURFACE_Z,
                                                rounds=0)
                target, mat = water_md, "water"
            elif kind == "plaza":
                continue              # laid in step 5a, before this loop
            else:
                # distinct lift per kind, plus a per-polygon nudge so two
                # overlapping polygons of the SAME kind aren't coplanar either
                z_off = (AREA_LIFT.get(kind, AREA_LIFT_DEFAULT)
                         + (ai % 5) * AREA_LIFT_STEP)
                me = (abs(geom.ring_area_m2(a["ring"])), ai)
                verts3, tris = _subdivided_area(
                    a["ring"], a.get("holes", []),
                    lambda x, y, zo=z_off: mesh_z(x, y) + zo,
                    max_edge=ground_edge,
                    # under finished pavement, or under a smaller ground polygon
                    # (a garden inside a square keeps its grass; the square is
                    # cut there, and vice versa) — see draped_cover
                    masked=lambda x, y, _me=me: (paved_at(x, y)
                                                 or cover(x, y) < _me))
                target, mat = area_md, AREA_MAT.get(kind, "grass")
                if not tris:
                    n_cut += 1
                    continue  # entirely under the road
        except Exception:
            continue  # one bad ring never kills the build
        _append_tris(target, verts3, tris, mat)
    counts["areas"] = len(graph["areas"])
    counts["areas_fully_paved"] = n_cut
    meshdata_to_object("Areas", area_md, subs["Areas"])
    meshdata_to_object("Water", water_md, subs["Areas"])

    # 6. buildings — recognizer-driven looks, part assembly, church spires
    tick(72, "buildings")
    veg_ctx = vegetation.make_context(graph)   # land cover + zoning samplers
    region, climate = recognizer.region_climate(graph["center"].get("lat"),
                                                graph["center"].get("lon"))
    rec_ctx = {"region": region, "climate": climate,
               "zone_at": veg_ctx["zone_at"]}
    n_b = n_spires = 0
    # Footprints that actually became walls, by index. Ground-floor retail is
    # gated on this below: a shop unit whose host was skipped for ANY reason is
    # a shopfront standing in open grass with no back, which is exactly what
    # part-covered outlines used to produce (52 of 1128 units in Prague r=500).
    built_blds = set()
    base_of_bld = {}
    if params.get("do_buildings", True):
        pier_md = geom.new_meshdata()
        merged = geom.new_meshdata()
        skip_outlines = _part_covered_outlines(graph["buildings"])
        for bi, b in enumerate(graph["buildings"]):
            if id(b) in skip_outlines:
                continue
            cx = sum(p[0] for p in b["ring"]) / len(b["ring"])
            cy = sum(p[1] for p in b["ring"]) / len(b["ring"])
            sink = roofs.BASE_SINK
            if _water_fraction(b["ring"], water_areas) >= 0.5:
                base_z = 0.0
                _pier_prism(pier_md, b["ring"])
            else:
                # Seat the building on the HIGHEST ground its footprint touches,
                # at pavement level — not on a single centroid sample. A
                # centroid seat leaves the uphill facade standing below the
                # surrounding surface, which is the other half of why
                # ground-floor shopfronts ended up behind paving: draping the
                # plaza fixed 47 of Prague's 77 buried units, the remaining 30
                # (up to 0.89 m) were buildings sunk into their own slope.
                # Walls then sink far enough to bridge the fall across the
                # footprint, so nothing floats on the downhill side.
                gz = [surface_z(x, y) for x, y in b["ring"]]
                base_z = max(gz)
                if any(in_plaza(x, y) for x, y in b["ring"]):
                    base_z += PLAZA_H    # flush with the square's paving
                sink = min(max(roofs.BASE_SINK, max(gz) - min(gz) + 0.25),
                           BASE_SINK_MAX)
            # Terraced neighbours share a party wall in OSM — both footprints
            # run along the same line, so both emit a wall face there and the
            # two are coplanar, back to back. building_inset() pulls each one
            # in by its own distance so no two ever land on the same plane.
            ring = inset_ring(b)
            if ring is None:
                continue
            try:
                b["look"] = recognizer.recognize(b, rec_ctx)
                b = {**b, "ring": ring}
                bmd = roofs.build_building(b, base_z, sink=sink)
            except Exception:
                continue
            if not (bmd and bmd["faces"]):
                continue
            built_blds.add(bi)
            base_of_bld[bi] = base_z
            # named/large churches get a tower + spire + cross (§3.5)
            if (b.get("kind") == "church" and not b.get("part")
                    and (b.get("name") or geom.ring_area_m2(b["ring"]) >= 200)):
                try:
                    smd = landmarks_gen.build_spire(
                        b["ring"], base_z, base_z + float(b.get("height") or 8.0))
                    if smd["faces"]:
                        geom.merge_meshdata(bmd, smd)
                        n_spires += 1
                except Exception:
                    pass
            if params.get("separate_buildings"):
                meshdata_to_object(f"Building {b['id']}", bmd, subs["Buildings"])
            else:
                geom.merge_meshdata(merged, bmd)
            n_b += 1
        if not params.get("separate_buildings"):
            meshdata_to_object("Buildings", merged, subs["Buildings"])
        meshdata_to_object("Piers", pier_md, subs["Buildings"])
    counts["buildings"] = n_b
    counts["spires"] = n_spires

    # 7. landmarks
    tick(84, "landmarks")
    n_lm = 0
    if params.get("do_landmarks", True):
        seg_by_road = {}
        for s in segs:
            seg_by_road.setdefault(s["road_idx"], s)
        for lm in landmark_spans:            # detected before the road sweep
            pts, elevs = [], []
            for ri in lm["road_idxs"]:
                s = seg_by_road.get(ri)
                if not s:
                    continue
                pts.extend(s["pts"] if not pts else s["pts"][1:])
                elevs.extend(s["elev"] if not elevs else s["elev"][1:])
            if len(pts) < 2:
                continue
            # The masonry must span the WHOLE deck, not just the carriageway:
            # a deck's footways are absorbed into the host as sidepaths, and the
            # road sweep lays them outboard of the carriageway edge. Sizing the
            # arch on carriageway width alone puts its parapets at that same
            # edge, so the pavements end up OUTSIDE the structure and invisible
            # from the deck. Symmetric (2x the widest walk) keeps both inboard.
            width = max(graph["roads"][ri]["width"] for ri in lm["road_idxs"])
            walk = 0.0
            for ri in lm["road_idxs"]:
                for sp in (graph["roads"][ri].get("sidepaths") or []):
                    walk = max(walk, max(0.0, float(sp.get("width") or 0.0)))
            width += 2.0 * walk
            try:
                if lm["kind"] == "suspension":
                    md = landmarks_gen.build_suspension(pts, elevs, width, lm.get("color"))
                else:
                    md = landmarks_gen.build_arch(pts, elevs, width, lm.get("color"),
                                                  water_y=WATER_SURFACE_Z,
                                                  towers=lm.get("towers", False),
                                                  ground=field.sample)
            except Exception:
                continue
            if md and md["faces"]:
                meshdata_to_object(f"Landmark {lm['kind']} {n_lm}", md, subs["Landmarks"])
                n_lm += 1
        # man_made verticals: water towers + industrial chimneys (§3.5)
        st_md = geom.new_meshdata()
        n_st = 0
        for s in (graph.get("structures") or [])[:200]:
            x, y = float(s["pos"][0]), float(s["pos"][1])
            try:
                if s["kind"] == "water_tower":
                    smd = landmarks_gen.build_water_tower(
                        (x, y), mesh_z(x, y), s.get("height"))
                else:
                    smd = landmarks_gen.build_chimney(
                        (x, y), mesh_z(x, y), s.get("height"))
            except Exception:
                continue
            if smd["faces"]:
                geom.merge_meshdata(st_md, smd)
                n_st += 1
        meshdata_to_object("Structures", st_md, subs["Landmarks"])
        counts["structures"] = n_st
    counts["landmarks"] = n_lm

    # 7b. ground-floor retail: shopfronts + attached signage.
    # Placement comes from OSM shop=/amenity= POIs (graph["pois"]), so retail
    # lands where the city actually has retail instead of on every street.
    tick(88, "shopfronts")
    counts["shops"] = 0
    counts["shops_orphaned"] = 0
    if params.get("do_shops", True) and built_blds:
        # Walls are built from inset_ring(), so plan the shopfronts on those
        # SAME rings — otherwise every unit stands off the facade it belongs to.
        # Buildings that produced no wall are marked no_shopfront rather than
        # dropped, because a unit's "bld" is an INDEX into this list and
        # removing entries would silently reattach every shop to a neighbour.
        inset = []
        for bi, b in enumerate(graph["buildings"]):
            ring = inset_ring(b) if bi in built_blds else None
            inset.append({**b, "ring": ring} if ring is not None
                         else {**b, "no_shopfront": True})
        try:
            units = shopfronts.plan(inset, graph["roads"], graph.get("pois") or [])
        except Exception as exc:
            print(f"[citybuilder] shopfront planning failed: {exc}")
            units = []
        # belt and braces: the planner must never hand back a unit on a
        # building that was not built, whatever future tiers get added to it
        kept = [u for u in units if u["bld"] in built_blds]
        counts["shops_orphaned"] = len(units) - len(kept)
        units = kept
        if units:
            # the SAME base the walls used, not a fresh terrain sample: an
            # over-water building's walls stand at 0.0 while field.sample()
            # there returns the riverbed, which floated its shops
            base_fn = lambda bi: base_of_bld.get(bi, 0.0)   # noqa: E731
            smd = shopfronts.build_units(units, inset, base_fn)
            if smd["faces"]:
                meshdata_to_object("Shopfronts", smd, subs["Buildings"])
                counts["shops"] = len(units)
            pmd = shopfronts.build_props(units, inset, base_fn)
            if pmd["faces"]:
                meshdata_to_object("Shop Clutter", pmd, subs["Props"])
            counts["shop_signs"] = _shop_lettering(units, inset, base_fn,
                                                   subs["Buildings"])

    # 8. props + trees (instanced)
    tick(92, "props")
    n_props = 0
    if params.get("do_props", True) or params.get("do_trees", True):
        def road_z(seg, station):
            cum = geom.arc_lengths(seg["pts"])
            if not cum or cum[-1] <= 0:
                return seg["elev"][0] if seg["elev"] else 0.0
            station = max(0.0, min(cum[-1], station))
            for i in range(1, len(cum)):
                if cum[i] >= station:
                    t = (station - cum[i - 1]) / max(1e-9, cum[i] - cum[i - 1])
                    return geom.lerp(seg["elev"][i - 1], seg["elev"][i], t)
            return seg["elev"][-1]

        def prop_ground(x, y):
            """Ground a prop stands on. Inside a square that is the PAVING, not
            the terrain under it — otherwise every bin, bollard and lamp on a
            plaza is planted PLAZA_H deep in its own pavement."""
            if in_plaza(x, y):
                return surface_z(x, y) + PLAZA_H
            return mesh_z(x, y)

        placements = props_gen.place_props(
            graph, network, road_z, prop_ground,
            {"props": params.get("do_props", True), "trees": params.get("do_trees", True)})
        # 3 species picked by hash for surveyed OSM trees (Phase 2 variety)
        for p in placements:
            if p["template"] == "tree":
                key = f"t{round(p['pos'][0] * 10)},{round(p['pos'][1] * 10)}"
                p["template"] = vegetation.pick_species(vegetation.hash01s(key))
        # forest/park interior fill (hash scatter, 1/90 m² forest, cap 3000)
        if params.get("do_vegetation", True):
            fills = vegetation.plan_area_trees(
                graph["areas"], veg_ctx, mesh_z, roads=graph["roads"],
                blocked=paved_at)
            for f in fills:
                lift = AREA_LIFT.get(f["area_kind"], AREA_LIFT_DEFAULT)
                placements.append({"template": f["species"],
                                   "pos": (f["x"], f["y"], f["z"] + lift),
                                   "rot_z": f["rot"], "scale": f["scale"]})
            counts["forest_trees"] = len(fills)
        template_meshes = {}
        for p in placements:
            tname = p["template"]
            if tname not in template_meshes:
                tmd = props_gen.TEMPLATES[tname]()
                tobj = meshdata_to_object(f"CBT {tname}", tmd, subs["Props"])
                if tobj is None:
                    continue
                tobj.hide_viewport = True
                tobj.hide_render = True
                template_meshes[tname] = tobj.data
            coll = (subs["Trees"] if tname in ("tree", "tree_columnar",
                                               "tree_broad", "shrub")
                    else subs["Props"])
            obj = bpy.data.objects.new(f"{tname}", template_meshes[tname])
            obj.location = p["pos"]
            obj.rotation_euler = (0, 0, p.get("rot_z", 0.0))
            s = p.get("scale", 1.0)
            obj.scale = (s, s, s)
            coll.objects.link(obj)
            n_props += 1
    counts["props"] = n_props

    # 8b. roadside vegetation — Slow-Roads-style verges, ONE merged object
    # per kind (26k tufts as 52k card quads, never 26k objects)
    tick(94, "vegetation")
    if params.get("do_vegetation", True):
        # tufts are inset past the road's own frame (see verge_inset), so they
        # stand on ground — 4 cm above the ground the camera sees, not 4 cm
        # above an ideal field the visible grid may be decimetres away from
        veg_z = lambda x, y: mesh_z(x, y) + 0.04   # noqa: E731

        def verge_inset(road):
            """Start the verge band where the road's own frame ends, so tufts
            land on ground instead of being planted on (and growing through)
            the footpath — and so `paved_at` doesn't just thin them away."""
            fh = profile.frame_half(road.get("width") or 7.0, road.get("class"),
                                    road.get("surface"), framed=framed,
                                    bridge=road.get("bridge"),
                                    at_junction=False)
            return max(vegetation.VERGE_INSET,
                       fh - float(road.get("width") or 7.0) / 2.0 + 0.35)

        inst = vegetation.plan_roadside(graph["roads"], veg_ctx, veg_z,
                                        blocked=paved_at, inset_of=verge_inset)
        grass = [i for i in inst if i["kind"] == "grass"]
        shrubs = [i for i in inst if i["kind"] == "shrub"]
        meshdata_to_object("Verge Grass", vegetation.grass_meshdata(grass),
                           subs["Vegetation"])
        meshdata_to_object("Verge Shrubs", vegetation.shrub_meshdata(shrubs),
                           subs["Vegetation"])
        counts["grass_tufts"] = len(grass)
        counts["verge_shrubs"] = len(shrubs)

    # 9. photoreal pass: edge bevel + sun/sky/atmosphere + view grade
    tick(95, "lighting")
    if params.get("edge_bevel", True):
        n_bev = 0
        for name in BEVEL_TARGETS:
            coll = subs.get(name)
            for obj in (coll.objects if coll else ()):
                if add_edge_bevel(obj) is not None:
                    n_bev += 1
        counts["bevelled"] = n_bev
    preset = params.get("lighting", "GOLDEN")
    if preset and str(preset).upper() != "NONE":
        cfg = lighting.apply(context, preset, radius=radius,
                             fog=params.get("atmosphere", True))
        counts["lighting"] = f"{preset} sun {cfg['elevation']:+.0f}deg"

    # 10. export payload on the scene + depth-buffer hygiene
    tick(97, "export data")
    setup_view_clipping(radius)
    counts["look"] = (f"wet {look['wetness']:.2f} macro {look['macro']:.2f} "
                      f"wear {look['wear']:.2f}")
    context.scene["cb_export"] = json.dumps(
        _export_payload(graph, solve, radius), separators=(",", ":"))
    return counts


def _export_payload(graph, solve, radius):
    # waysplit cuts one OSM way into parts at every junction node; the game
    # contract wants one road per OSM way, so parts are stitched back together
    # here (they are adjacent and in order, and share their cut vertex).
    groups = []
    index = {}
    for i, r in enumerate(graph["roads"]):
        key = r.get("parent_id", r.get("id"))
        gi = index.get(key)
        if gi is None:
            index[key] = len(groups)
            groups.append([i])
        else:
            groups[gi].append(i)

    roads_out = []
    for members in groups:
        members.sort(key=lambda i: graph["roads"][i].get("part", 0))
        head = graph["roads"][members[0]]
        pts, prof = [], []
        for i in members:
            r = graph["roads"][i]
            cum = geom.arc_lengths(r["pts"])
            try:
                zs = list(solve.profile(i, cum))
            except Exception:
                zs = [0.0] * len(r["pts"])
            skip = 1 if (pts and r["pts"] and pts[-1] == r["pts"][0]) else 0
            pts.extend(r["pts"][skip:])
            prof.extend(zs[skip:])
        if len(prof) < len(pts):
            prof += [prof[-1] if prof else 0.0] * (len(pts) - len(prof))
        total = geom.arc_lengths(pts)[-1] if len(pts) >= 2 else 0.0
        drivable = head["class"] not in overpass.NON_DRIVABLE
        roads_out.append({
            "id": f"road_{head.get('parent_id', head['id'])}",
            "name": head.get("name"), "class": head["class"],
            "drivable": drivable, "width_m": round(head["width"], 2),
            "lanes": head.get("lanes") or 0,
            "oneway": bool(head.get("oneway")),
            "roundabout": bool(head.get("roundabout")),
            "bridge": bool(head.get("bridge")), "tunnel": bool(head.get("tunnel")),
            "maxspeed": head.get("maxspeed"),
            "surface": head.get("surface") or SURFACE_EXPORT.get(head["class"],
                                                                 "asphalt-worn"),
            "length_m": round(total, 2),
            "centerline": [[round(p[0], 2), round(z, 2), round(-p[1], 2)]
                           for p, z in zip(pts, prof)],
        })
    buildings_out = []
    for b in graph["buildings"]:
        cx = sum(p[0] for p in b["ring"]) / len(b["ring"])
        cy = sum(p[1] for p in b["ring"]) / len(b["ring"])
        tier = "landmark" if (b["height"] >= 70 or b.get("name")) else "standard"
        buildings_out.append({"id": f"bld_{b['id']}", "name": b.get("name"),
                              "tier": tier, "position": [round(cx, 2), 0, round(-cy, 2)]})
    return {
        "city": graph["center"].get("name") or "OSM City",
        "origin": {"lat": graph["center"].get("lat"), "lon": graph["center"].get("lon")},
        "bounds": {"minX": -radius, "maxX": radius, "minZ": -radius, "maxZ": radius},
        "radius": radius,
        "roads": roads_out,
        "buildings": buildings_out,
        "devices": [],  # filled by props placement in a later pass
    }