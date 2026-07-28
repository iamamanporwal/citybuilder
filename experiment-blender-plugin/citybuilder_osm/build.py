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
PLAZA_H = 0.14         # paver slab above the ground it stands on
PLAZA_MAX_TILT = 0.8   # ... but never more than this above its mean ground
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


def _absorbed_by_plaza(pts, in_plaza):
    """Is this whole centreline inside a plaza? (start, middle and end tested)"""
    if len(pts) < 2:
        return False
    probes = (pts[0], pts[len(pts) // 2], pts[-1])
    return all(in_plaza(p[0], p[1]) for p in probes)


def pavement_mask(segs, juncs, framed=True, margin=PAVE_MARGIN):
    """(x, y) -> True under finished road surface: carriageway + reveal + curb
    + verge + footpath for every ribbon, plus each junction pad and its corner
    bands. Bridges are excluded — their deck is in the air, the ground below it
    is real ground.

    Two things use it. Draped areas get cut out of it (OSM parks and greens
    routinely run to the road centreline, and lifted a few cm over the
    conformed ground they rendered as grass lying on the carriageway), and the
    verge planner rejects against it (tufts sat on the sidewalk, base on the
    terrain 16 cm below, so blades grew through the slabs).
    """
    grid = geom.SpatialGrid(cell=24.0)
    n = 0
    for s in segs:
        pts = s.get("pts") or ()
        if len(pts) < 2 or s.get("bridge"):
            continue
        r = margin + profile.frame_half(
            s["width"], s.get("cls"), s.get("surface"), framed=framed,
            bridge=False, at_junction=False)
        for i in range(len(pts) - 1):
            grid.insert_segment(pts[i], pts[i + 1], (pts[i], pts[i + 1], r),
                                pad=r)
            n += 1
    for j in juncs:
        cx, cy = j["center"]
        r = 0.0
        for a in j.get("arms") or ():
            fh = profile.frame_half(a["width"], a.get("cls"), framed=framed)
            d = math.hypot(a["p"][0] - cx, a["p"][1] - cy)
            r = max(r, math.hypot(d, fh))   # the pad's outermost corner point
        if r > 0.0:
            c = (cx, cy)
            grid.insert_segment(c, c, (c, c, r + margin), pad=r + margin)
            n += 1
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
    solve = elevation.solve(graph["roads"], field)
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
    # ground height as the terrain MESH sees it (sink included) — areas, props
    # and greenery use this so nothing pokes through the conformed ground
    conformed_z = terrain.make_conform_sampler(field, corridors, sink=ROAD_SINK)
    # ... and the same field at PAVEMENT level (no sink), for solids that must
    # stand on the road surface rather than on the terrain beside it
    paved_z = terrain.make_conform_sampler(field, corridors)
    # footprint of everything paved: areas get cut out of it, verges rejected
    paved_at = pavement_mask(segs, juncs, framed=framed)
    in_plaza = plaza_index(graph["areas"])

    # segments a plaza polygon already paves — see PLAZA_ABSORBS
    absorbed = {s["road_idx"] for s in segs
                if s["cls"] in PLAZA_ABSORBS
                and _absorbed_by_plaza(s["pts"], in_plaza)}
    counts["plaza_absorbed"] = len(absorbed)

    # 3. junction pads (skipped where every arm is plaza-paved already)
    tick(38, "junctions")
    jm = geom.new_meshdata()
    n_j = 0
    use_kit = params.get("junction_kit", True)
    fam_counts = {}
    for j in juncs:
        arms = j.get("arms") or ()
        if arms and all(a["seg_idx"] in absorbed for a in arms):
            continue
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
                # ride the ground the plaza actually stands on: an absolute
                # 0.0 base floated (or buried) the slab on any relief, and sat
                # coplanar with flat terrain. paved_z (no road sink) keeps the
                # slab a clear PLAZA_H above any pedestrian street it swallows
                # — in an old town the plaza polygon routinely covers them.
                ring = a["ring"]
                zs = [paved_z(x, y) for x, y in ring]
                mean = sum(zs) / len(zs)
                # a flat slab on the MEAN ground dips below the road at the
                # high end; sit it on the highest ground it covers (capped, so
                # one outlier vertex can't stilt the whole square into the air)
                top = min(max(zs), mean + PLAZA_MAX_TILT) + PLAZA_H
                geom.add_prism(area_md, ring, min(zs) - 1.2, top, "curb",
                               mat_top="paver", holes=a.get("holes", []))
                continue
            else:
                # distinct lift per kind, plus a per-polygon nudge so two
                # overlapping polygons of the SAME kind aren't coplanar either
                z_off = (AREA_LIFT.get(kind, AREA_LIFT_DEFAULT)
                         + (ai % 5) * AREA_LIFT_STEP)
                verts3, tris = _subdivided_area(
                    a["ring"], a.get("holes", []),
                    lambda x, y, zo=z_off: conformed_z(x, y) + zo,
                    masked=paved_at)
                target, mat = area_md, AREA_MAT.get(kind, "grass")
                if not tris:
                    n_cut += 1
                    continue  # entirely under the road
        except Exception:
            continue  # one bad ring never kills the build
        base = len(target["verts"])
        target["verts"].extend(verts3)
        for t in tris:
            target["faces"].append([base + t[0], base + t[1], base + t[2]])
            target["mats"].append(mat)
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
    if params.get("do_buildings", True):
        pier_md = geom.new_meshdata()
        merged = geom.new_meshdata()
        skip_outlines = _part_covered_outlines(graph["buildings"])
        for b in graph["buildings"]:
            if id(b) in skip_outlines:
                continue
            cx = sum(p[0] for p in b["ring"]) / len(b["ring"])
            cy = sum(p[1] for p in b["ring"]) / len(b["ring"])
            if _water_fraction(b["ring"], water_areas) >= 0.5:
                base_z = 0.0
                _pier_prism(pier_md, b["ring"])
            else:
                base_z = field.sample(cx, cy)
            try:
                b["look"] = recognizer.recognize(b, rec_ctx)
                # Terraced neighbours share a party wall in OSM — both
                # footprints run along the same line, so both emit a wall face
                # there and the two are coplanar, back to back. That was 846 of
                # 1856 contested pixels in test_flicker.py, the largest single
                # source in the scene. Pulling every footprint in by
                # BUILDING_INSET leaves a 4 cm cavity between neighbours:
                # invisible at any distance, impossible to z-fight.
                b = {**b, "ring": geom.offset_ring(b["ring"], -BUILDING_INSET)}
                bmd = roofs.build_building(b, base_z)
            except Exception:
                continue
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
                        (x, y), conformed_z(x, y), s.get("height"))
                else:
                    smd = landmarks_gen.build_chimney(
                        (x, y), conformed_z(x, y), s.get("height"))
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
    if params.get("do_shops", True):
        # Walls are built from rings pulled in by BUILDING_INSET, so plan the
        # shopfronts on those SAME inset rings — otherwise every unit sits
        # BUILDING_INSET proud of the facade it belongs to.
        inset = [{**b, "ring": geom.offset_ring(b["ring"], -BUILDING_INSET)}
                 if len(b.get("ring") or ()) >= 3 else b
                 for b in graph["buildings"]]
        try:
            units = shopfronts.plan(inset, graph["roads"], graph.get("pois") or [])
        except Exception as exc:
            print(f"[citybuilder] shopfront planning failed: {exc}")
            units = []
        if units:
            base_of = {}
            for u in units:
                bi = u["bld"]
                if bi not in base_of:
                    ring = graph["buildings"][bi]["ring"]
                    cx = sum(p[0] for p in ring) / len(ring)
                    cy = sum(p[1] for p in ring) / len(ring)
                    base_of[bi] = field.sample(cx, cy)
            base_fn = lambda bi: base_of.get(bi, 0.0)   # noqa: E731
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

        placements = props_gen.place_props(
            graph, network, road_z, field.sample,
            {"props": params.get("do_props", True), "trees": params.get("do_trees", True)})
        # 3 species picked by hash for surveyed OSM trees (Phase 2 variety)
        for p in placements:
            if p["template"] == "tree":
                key = f"t{round(p['pos'][0] * 10)},{round(p['pos'][1] * 10)}"
                p["template"] = vegetation.pick_species(vegetation.hash01s(key))
        # forest/park interior fill (hash scatter, 1/90 m² forest, cap 3000)
        if params.get("do_vegetation", True):
            fills = vegetation.plan_area_trees(
                graph["areas"], veg_ctx, conformed_z, roads=graph["roads"],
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
        veg_z = lambda x, y: conformed_z(x, y) + 0.04  # ride the lawn band top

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