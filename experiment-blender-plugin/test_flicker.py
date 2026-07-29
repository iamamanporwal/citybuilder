"""test_flicker.py — measure z-fighting the way the driver sees it.

The surface audit (test_surface_audit.py) finds surfaces that are stacked; this
finds the ones that actually *fight for pixels*, which is what reads as
"textures flickering" when the camera moves.

Method, per camera pose:
  1. Render an ID image: Workbench, flat lighting, AA off, every material given
     a unique linear colour → each pixel names the material that won the depth
     test. Written as half-float EXR so the colour survives exactly.
  2. Dolly the camera DOLLY_M forward and render again.
  3. Every pixel whose material changed is either (a) parallax at a silhouette
     or (b) a z-fight. Discriminate by ray-casting that pixel: if the first two
     surfaces along the ray are within Z_CONTEST of each other, the two were
     contesting the same depth → z-fight. Silhouette parallax has a large depth
     jump and is ignored.

Poses come from the scene's own `cb_export` road list: driver eye height 1.6 m
on drivable centrelines, looking along the road — the camera the product is
judged from.

    blender -b <file.blend> --python test_flicker.py -- \
        [n_poses] [--json out.json] [--gate] [--shots dir]

--gate exits non-zero when z-fight pixels exceed GATE_PPM of the frame.
"""
import json
import math
import os
import sys

import bpy
import numpy as np
from mathutils import Vector

argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []


def _opt(name, default=None):
    if name in argv:
        i = argv.index(name)
        val = argv[i + 1]
        del argv[i:i + 2]
        return val
    return default


JSON_OUT = _opt("--json")
SHOTS = _opt("--shots")
GRID = int(_opt("--grid", 0))     # >0: material-blind lattice sweep, step in px
GATE = "--gate" in argv
argv = [a for a in argv if not a.startswith("--")]
N_POSES = int(argv[0]) if argv else 8

RES_X, RES_Y = 960, 540
DOLLY_M = 0.03          # camera step between the two renders
EYE_H = 1.6             # driver eye height above the road surface
GATE_PPM = 100.0        # spec §5: < 0.01 % of frame
GRID_GATE_PCT = 0.5     # --grid: share of VISIBLE SURFACE allowed to contest.
                        # Not comparable to GATE_PPM — that is a fraction of the
                        # whole frame including sky, this is a fraction of the
                        # surface actually hit, and it counts same-material
                        # fights the render method cannot see at all.
TMP = bpy.app.tempdir

# Two surfaces contest a pixel when their depths are closer than the depth
# buffer can resolve THERE. Resolution of a 24-bit buffer at distance z is
# ~z^2 (1/near - 1/far) / 2^24, so the window has to grow with distance instead
# of being one constant: a fixed 4 cm window called every pair of adjacent
# building walls a z-fight (they are 4 cm apart and resolve perfectly at 30 m),
# while being far too generous at 300 m.
NEAR, FAR = 0.4, 2400.0
Z_CONTEST_MIN = 0.002   # 2 mm: below this, treat as coplanar regardless
Z_CONTEST_SLACK = 4.0   # flag anything within this many depth quanta
NORMAL_ALIGN = 0.866    # |dot(n1, n2)| >= this (30 deg) = coplanar, not a corner
PLANE_TOL_MIN = 0.01    # each face's centroid must lie this close to the other's
                        # plane before the pair counts as coplanar (see below)


def contest_window(dist):
    quantum = dist * dist * (1.0 / NEAR - 1.0 / FAR) / float(1 << 24)
    return max(Z_CONTEST_MIN, Z_CONTEST_SLACK * quantum)


# --------------------------------------------------------------- material ids
def encode_ids():
    """Give every material a unique linear viewport colour; return id -> name.

    4 levels per channel (0, 1/3, 2/3, 1) x 3 channels = 64 slots, extended by
    a 4th "bank" via alpha-free blue steps when needed. Half-float EXR keeps
    them exactly distinguishable, and the decode is a round() so tone-mapping
    or compression cannot confuse two ids.
    """
    mats = sorted(bpy.data.materials, key=lambda m: m.name)
    names = {}
    L = 6  # levels per channel -> 216 ids
    for i, m in enumerate(mats):
        idx = i + 1  # 0 is reserved for the background
        r = idx % L
        g = (idx // L) % L
        b = (idx // (L * L)) % L
        m.diffuse_color = (r / (L - 1.0), g / (L - 1.0), b / (L - 1.0), 1.0)
        names[idx] = m.name
    return names, L


def decode(arr, L):
    """(H, W, 3) float image -> (H, W) int material ids."""
    q = np.clip(np.rint(arr * (L - 1.0)), 0, L - 1).astype(np.int32)
    return q[..., 0] + L * q[..., 1] + L * L * q[..., 2]


# ------------------------------------------------------------------ rig setup
def setup(scene):
    scene.render.engine = "BLENDER_WORKBENCH"
    sh = scene.display.shading
    sh.light = "FLAT"
    sh.color_type = "MATERIAL"
    sh.show_specular_highlight = False
    sh.show_shadows = False
    sh.show_cavity = False
    sh.show_object_outline = False
    scene.display.render_aa = "OFF"
    scene.render.film_transparent = False
    scene.render.resolution_x, scene.render.resolution_y = RES_X, RES_Y
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.render.image_settings.color_mode = "RGB"
    scene.render.image_settings.color_depth = "16"
    scene.render.dither_intensity = 0.0
    scene.view_settings.view_transform = "Standard"
    scene.view_settings.look = "None"
    scene.view_settings.exposure = 0.0
    scene.view_settings.gamma = 1.0
    if scene.world:
        scene.world.color = (0.0, 0.0, 0.0)


def read_exr(path):
    img = bpy.data.images.load(path)
    w, h, ch = img.size[0], img.size[1], img.channels
    buf = np.empty(w * h * ch, dtype=np.float32)
    img.pixels.foreach_get(buf)
    bpy.data.images.remove(img)
    return buf.reshape(h, w, ch)[..., :3]


def render_to(scene, path):
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    real = path if os.path.exists(path) else path + ".exr"
    return read_exr(real)


# --------------------------------------------------------------------- poses
def driver_poses(scene, n):
    """Deterministic driver-eye poses from the export payload's drivable roads.

    Falls back to a ring of poses around the origin when no payload exists.
    """
    poses = []
    raw = scene.get("cb_export")
    roads = []
    if raw:
        try:
            roads = [r for r in json.loads(raw)["roads"]
                     if r.get("drivable") and len(r.get("centerline") or ()) >= 2]
        except Exception:
            roads = []
    roads.sort(key=lambda r: -r.get("length_m", 0.0))
    for r in roads:
        if len(poses) >= n:
            break
        cl = r["centerline"]           # [x, y_up, z] with z = -north
        # Pick the vertex that STARTS the middle segment. `len(cl) // 2` indexes
        # the final vertex of a 2-point centreline, so p0 and p1 came out
        # identical, the pose was dropped as degenerate, and every straight road
        # in the city fell through to the fallback ring below — 7 of 8 poses were
        # aimed at the origin from 60 m and never saw a facade at driver height.
        k = min(len(cl) - 2, len(cl) // 2)
        ax, ay, az = cl[k]
        bx, by, bz = cl[k + 1]
        # export axes -> scene axes: (x, y_north = -z, z_up = y)
        p0 = Vector((ax, -az, ay + EYE_H))
        p1 = Vector((bx, -bz, by + EYE_H))
        if (p1 - p0).length < 1e-3:
            continue
        d = (p1 - p0).normalized()
        poses.append((p0 - d * 6.0, p0 + d * 30.0, r.get("name") or r["id"]))
    i = 0
    while len(poses) < n:      # fallback ring
        a = 2 * math.pi * i / max(1, n)
        i += 1
        poses.append((Vector((60 * math.cos(a), 60 * math.sin(a), EYE_H)),
                      Vector((0, 0, EYE_H)), f"ring{i}"))
    return poses[:n]


def pixel_rays(cam, scene, xs, ys):
    """Camera-space ray directions (world) for pixel coords, via view_frame."""
    frame = cam.data.view_frame(scene=scene)          # TR, BR, BL, TL at z=-1
    tr, br, bl, tl = [cam.matrix_world @ v for v in frame]
    org = cam.matrix_world.translation
    out = []
    for x, y in zip(xs, ys):
        u = (x + 0.5) / RES_X
        v = (y + 0.5) / RES_Y                          # EXR rows are bottom-up
        top = tl + (tr - tl) * u
        bot = bl + (br - bl) * u
        p = bot + (top - bot) * v
        out.append((org, (p - org).normalized()))
    return out


def contested(scene, deps, org, d):
    """True when the two front-most surfaces along the ray are closer than the
    depth buffer can resolve at that distance AND roughly parallel.

    Both conditions are needed. Depth alone flags every place two surfaces MEET
    at an edge — a wall standing on a pavement, a roof against a facade — where
    rays near the edge hit both within microns but nothing fights, because the
    surfaces diverge immediately. Coplanar surfaces (the real defect) have
    near-parallel normals; a corner does not.
    """
    return contest_detail(scene, deps, org, d) is not None


def contest_detail(scene, deps, org, d):
    """As contested(), but returns ((mat_a, mat_b), (obj_a, obj_b), dist) so a
    caller can attribute the fight, or None when nothing is contesting.

    Attribution is what makes a number actionable: "3 ppm" says a scene is
    nearly clean, but "62 % of it is building_wall against itself" says which
    line of code to go and change.
    """
    hit, loc, n1, _f, o1, _m = scene.ray_cast(deps, org, d)
    if not hit:
        return None
    d0 = (loc - org).length
    # Re-cast past the first surface, SKIPPING the face we just left.
    #
    # This is the whole ballgame. Restarting a fixed 1e-4 m past the hit looks
    # safe and is not: a city sits 400-700 m from the world origin, where float
    # resolution is ~3e-5 m, so 0.1 mm is a couple of epsilons and the ray
    # simply hits the SAME polygon again. Every such self-hit then looks like
    # two perfectly coplanar surfaces 0.1 mm apart — a textbook z-fight that
    # does not exist. Measured on Prague r=500 that artefact WAS the metric:
    # it manufactured 469 "contested" samples, all of them one face reported
    # twice, and it moved not at all when the real geometry was changed.
    hit2 = None
    p = loc
    for _ in range(8):
        h, l2, nn, ff, oo, _mm = scene.ray_cast(deps, p + d * 1e-4, d)
        if not h:
            return None
        if oo == o1 and ff == _f:
            p = l2              # same polygon again: step past it and retry
            continue
        hit2, loc2, n2, _f2, o2 = h, l2, nn, ff, oo
        break
    if not hit2:
        return None
    if (loc2 - loc).length > contest_window(d0):
        return None
    if n1.length > 1e-6 and n2.length > 1e-6:
        if abs(n1.normalized().dot(n2.normalized())) < NORMAL_ALIGN:
            return None         # two surfaces meeting at an edge, not fighting
    # ...but NORMAL_ALIGN alone does not exclude corners, and that was wrong for
    # years. A curved facade polygonised into 40 segments meets itself at ~9 deg
    # corners, which sail through a 30 deg test, and a ray grazing one hits both
    # faces microns apart. Those two faces are not fighting: they meet and
    # diverge. In a GENUINE coplanar pair each face's centroid lies in the
    # other's plane; at a corner it does not. Without this the metric is
    # dominated by the polygon count of curved buildings.
    tol = max(PLANE_TOL_MIN, contest_window(d0))
    pa, ca = _face_plane(o1, _f)
    pb, cb = _face_plane(o2, _f2)
    if pa and pb:
        if (abs(pa[0].dot(cb) - pa[1]) > tol
                or abs(pb[0].dot(ca) - pb[1]) > tol):
            return None
    return ((_mat_at(o1, _f), _mat_at(o2, _f2)), (_obj_name(o1), _obj_name(o2)),
            d0, loc, (loc2 - loc).length)


def _face_plane(ob, fi):
    """((world normal, offset), world centroid) for a hit face, or (None, None)."""
    if ob is None or ob.type != "MESH":
        return None, None
    try:
        p = ob.data.polygons[fi]
    except (IndexError, AttributeError, ReferenceError):
        return None, None
    mw = ob.matrix_world
    n = mw.to_3x3() @ p.normal
    if n.length < 1e-9:
        return None, None
    n = n.normalized()
    c = mw @ p.center
    return (n, n.dot(c)), c


def _obj_name(ob):
    return ob.name if ob else "?"


def _mat_at(ob, face_index):
    """Material on a specific face of a hit object."""
    if ob is None or ob.type != "MESH":
        return "?"
    me = ob.data
    try:
        idx = me.polygons[face_index].material_index
        return me.materials[idx].name if me.materials and idx < len(me.materials) else "?"
    except (IndexError, AttributeError, ReferenceError):
        return "?"


# ---------------------------------------------------------------------- main
scene = bpy.context.scene
names, L = encode_ids()
setup(scene)
deps = bpy.context.evaluated_depsgraph_get()

cam_data = bpy.data.cameras.new("CB Flicker")
cam_data.lens = 32.0
cam_data.clip_start, cam_data.clip_end = 0.4, 2400.0
cam = bpy.data.objects.new("CB Flicker", cam_data)
scene.collection.objects.link(cam)
scene.camera = cam

poses = driver_poses(scene, N_POSES)
total_px = RES_X * RES_Y
report = {"poses": [], "resolution": [RES_X, RES_Y], "dolly_m": DOLLY_M}
worst_pairs = {}
sum_fight = 0


def aim(eye, target):
    d = (target - eye)
    if d.length < 1e-6:
        return None
    d.normalize()
    cam.location = eye
    cam.rotation_euler = (math.pi / 2 - math.asin(max(-1.0, min(1.0, d.z))),
                          0.0, math.atan2(d.y, d.x) - math.pi / 2)
    bpy.context.view_layer.update()
    return d


if GRID:
    # ---- material-blind sweep ----------------------------------------------
    # The two-render method above can only see a fight when the WINNING material
    # changes between frames, so two coplanar faces of the same material — a
    # building wall against another building wall, a frame against a frame — are
    # invisible to it no matter how hard they flicker. This mode ignores the
    # renders entirely and ray-casts a fixed lattice of pixels, asking each one
    # directly whether two near-parallel surfaces are inside the depth buffer's
    # resolution there. Slower per pixel, but it cannot be fooled by materials.
    mat_pairs, obj_pairs = {}, {}
    dist_hist, gap_hist, hot = {}, {}, {}
    sum_hit = sum_contested = 0

    def _bucket(v, edges):
        for e in edges:
            if v < e:
                return e
        return None
    for pi, (eye, target, label) in enumerate(poses):
        if aim(eye, target) is None:
            continue
        xs = np.arange(0, RES_X, GRID)
        ys = np.arange(0, RES_Y, GRID)
        gx, gy = np.meshgrid(xs, ys)
        gx, gy = gx.ravel(), gy.ravel()
        rays = pixel_rays(cam, scene, gx, gy)
        n_hit = n_con = 0
        for org, rd in rays:
            det = contest_detail(scene, deps, org, rd)
            if det is None:
                if scene.ray_cast(deps, org, rd)[0]:
                    n_hit += 1
                continue
            n_hit += 1
            n_con += 1
            (m1, m2), (o1, o2), dist, loc, gap = det
            mk = " <-> ".join(sorted((m1, m2)))
            ok = " <-> ".join(sorted((o1, o2)))
            mat_pairs[mk] = mat_pairs.get(mk, 0) + 1
            obj_pairs[ok] = obj_pairs.get(ok, 0) + 1
            # Distance and gap are what separate the two possible causes.
            # Coincident geometry fights at ANY range and shows a sub-millimetre
            # gap; sound geometry seen far away fights only past a few hundred
            # metres with a gap of centimetres. They need opposite fixes, so
            # never report one number without these.
            db = _bucket(dist, (25, 50, 100, 200, 400, 800, 1e9))
            dist_hist[db] = dist_hist.get(db, 0) + 1
            gb = _bucket(gap, (0.001, 0.005, 0.02, 0.05, 0.15, 1e9))
            gap_hist[gb] = gap_hist.get(gb, 0) + 1
            cell = (round(loc.x / 10) * 10, round(loc.y / 10) * 10)
            hot[cell] = hot.get(cell, 0) + 1
        sum_hit += n_hit
        sum_contested += n_con
        pct = 100.0 * n_con / max(1, n_hit)
        print(f"[grid] pose {pi} {label[:30]:<30} sampled {len(rays):5d}  "
              f"hit {n_hit:5d}  contested {n_con:5d}  ({pct:5.2f} % of surface)")
    pct = 100.0 * sum_contested / max(1, sum_hit)
    print(f"\n[grid] {sum_contested} / {sum_hit} surface samples contested "
          f"= {pct:.2f} % of visible surface is z-fighting")
    print("\n[grid] by MATERIAL pair:")
    for k, v in sorted(mat_pairs.items(), key=lambda kv: -kv[1])[:14]:
        print(f"        {v:6d}  {100.0 * v / max(1, sum_contested):5.1f} %  {k}")
    print("\n[grid] by OBJECT pair:")
    for k, v in sorted(obj_pairs.items(), key=lambda kv: -kv[1])[:14]:
        print(f"        {v:6d}  {100.0 * v / max(1, sum_contested):5.1f} %  {k}")
    print("\n[grid] by DISTANCE from camera (m):")
    for k in sorted(dist_hist):
        lbl = "800+" if k > 1e8 else f"<{k:g}"
        print(f"        {dist_hist[k]:6d}  "
              f"{100.0 * dist_hist[k] / max(1, sum_contested):5.1f} %  {lbl}")
    print("\n[grid] by SURFACE GAP (m) — sub-mm means coincident geometry, "
          "cm means depth precision at range:")
    for k in sorted(gap_hist):
        lbl = "0.15+" if k > 1e8 else f"<{k:g}"
        print(f"        {gap_hist[k]:6d}  "
              f"{100.0 * gap_hist[k] / max(1, sum_contested):5.1f} %  {lbl}")
    print("\n[grid] hottest 10 m cells (scene x, y):")
    for k, v in sorted(hot.items(), key=lambda kv: -kv[1])[:10]:
        print(f"        {v:6d}  at ({k[0]:+.0f}, {k[1]:+.0f})")
    report.update({"mode": "grid", "grid_step": GRID,
                   "samples_hit": sum_hit, "contested": sum_contested,
                   "contested_pct": round(pct, 3),
                   "material_pairs": dict(sorted(mat_pairs.items(),
                                                 key=lambda kv: -kv[1])[:30]),
                   "object_pairs": dict(sorted(obj_pairs.items(),
                                               key=lambda kv: -kv[1])[:30])})
    if JSON_OUT:
        json.dump(report, open(JSON_OUT, "w"), indent=1)
        print(f"\n[grid] json -> {os.path.abspath(JSON_OUT)}")
    if GATE and pct > GRID_GATE_PCT:
        print(f"[gate] FAILED: {pct:.2f} % > {GRID_GATE_PCT} %")
        sys.exit(1)
    print("[gate] " + ("all thresholds met" if pct <= GRID_GATE_PCT else "FAILED"))
    sys.exit(0)

for pi, (eye, target, label) in enumerate(poses):
    d = (target - eye)
    if d.length < 1e-6:
        continue
    d.normalize()
    cam.location = eye
    cam.rotation_euler = (math.pi / 2 - math.asin(max(-1.0, min(1.0, d.z))),
                          0.0, math.atan2(d.y, d.x) - math.pi / 2)
    bpy.context.view_layer.update()
    a = decode(render_to(scene, os.path.join(TMP, f"flick_{pi}_a.exr")), L)
    cam.location = eye + d * DOLLY_M
    bpy.context.view_layer.update()
    b = decode(render_to(scene, os.path.join(TMP, f"flick_{pi}_b.exr")), L)

    changed = (a != b) & (a > 0) & (b > 0)
    ys, xs = np.nonzero(changed)
    n_changed = len(xs)
    # ray-cast a bounded sample of the changed pixels; scale the verdict up
    cap = 4000
    step = max(1, n_changed // cap)
    sel = slice(None, None, step)
    cam.location = eye
    bpy.context.view_layer.update()
    rays = pixel_rays(cam, scene, xs[sel], ys[sel])
    fight = 0
    pairs = {}
    for (org, rd), x, y in zip(rays, xs[sel], ys[sel]):
        if not contested(scene, deps, org, rd):
            continue
        fight += 1
        key = " <-> ".join(sorted((names.get(int(a[y, x]), "?"),
                                   names.get(int(b[y, x]), "?"))))
        pairs[key] = pairs.get(key, 0) + 1
    scaled = int(round(fight * step))
    sum_fight += scaled
    for k, v in pairs.items():
        worst_pairs[k] = worst_pairs.get(k, 0) + v * step
    report["poses"].append({
        "label": label, "eye": [round(c, 1) for c in eye],
        "changed_px": n_changed, "zfight_px": scaled,
        "zfight_ppm": round(1e6 * scaled / total_px, 1),
        "pairs": dict(sorted(pairs.items(), key=lambda kv: -kv[1])[:5])})
    print(f"[flicker] pose {pi} {label[:34]:<34} changed {n_changed:6d}  "
          f"z-fight {scaled:6d}  ({1e6 * scaled / total_px:7.1f} ppm)")
    if SHOTS:
        os.makedirs(SHOTS, exist_ok=True)
        scene.render.image_settings.file_format = "PNG"
        scene.render.filepath = os.path.join(SHOTS, f"flicker_pose{pi}.png")
        bpy.ops.render.render(write_still=True)
        scene.render.image_settings.file_format = "OPEN_EXR"

n = max(1, len(report["poses"]))
mean_ppm = 1e6 * sum_fight / (total_px * n)
report["mean_zfight_ppm"] = round(mean_ppm, 1)
report["pairs"] = dict(sorted(worst_pairs.items(), key=lambda kv: -kv[1])[:15])
print(f"\n[flicker] {n} poses, mean z-fight {mean_ppm:.1f} ppm "
      f"({mean_ppm / 1e4:.4f} % of frame)   gate < {GATE_PPM} ppm")
for k, v in list(report["pairs"].items())[:10]:
    print(f"            {int(v):7d}  {k}")

if JSON_OUT:
    json.dump(report, open(JSON_OUT, "w"), indent=1)
    print(f"[flicker] json -> {os.path.abspath(JSON_OUT)}")

if GATE and mean_ppm > GATE_PPM:
    print(f"[gate] FAILED: {mean_ppm:.1f} ppm > {GATE_PPM} ppm")
    sys.exit(1)
print("[gate] " + ("all thresholds met" if mean_ppm <= GATE_PPM else "FAILED"))
