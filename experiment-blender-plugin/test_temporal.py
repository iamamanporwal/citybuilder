"""test_temporal.py — measure the flicker you actually SEE when the camera moves.

test_flicker.py measures z-fighting: two surfaces trading depth. That is one
cause of shimmer and not the common one. What a user reports as "the textures
flicker" is TEMPORAL INSTABILITY — the shaded result of a pixel changing frame
to frame by more than the camera's motion can explain. Noisy shadows, a coarse
volumetric grid and specular aliasing all produce it while the depth buffer is
perfectly clean, which is why a scene can pass the z-fight gate and still crawl.

Method, per pose:
  1. Render N frames along a SLOW camera dolly (STEP_M per frame). The step is
     small enough that genuine content change between frames is tiny, so almost
     any large per-pixel change is instability rather than parallax.
  2. Render at 1 TAA sample. This is the point: the interactive viewport
     restarts its accumulation on every camera move, so while you are moving you
     are looking at roughly a one-sample image. Measuring a 64-sample final
     render answers a question nobody asked — it converges away the very noise
     being complained about.
  3. Score = share of surface pixels whose luminance moves more than THRESH
     between consecutive frames, ignoring the sky.

--ablate lets one suspect be switched off at a time on an already-built scene,
so cause is established by measurement instead of argument:

    blender -b prague.blend --python test_temporal.py -- \
        [n_poses] [--ablate atmosphere|shadows|volumetrics|bevel|specular|none]
        [--samples N] [--json out.json] [--shots dir]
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


ABLATE = _opt("--ablate", "none")
JSON_OUT = _opt("--json")
SHOTS = _opt("--shots")
SAMPLES = int(_opt("--samples", 1))
# --step 0 is the CONTROL, and it is not optional rigour. It renders the same
# camera repeatedly: any pixel that changes then is render nondeterminism, not
# flicker. Without subtracting that floor a "36 % unstable" headline can be
# entirely the renderer reseeding itself, which is a fact about the harness and
# tells you nothing whatsoever about the scene.
STEP_OVERRIDE = _opt("--step")
GATE = "--gate" in argv
argv = [a for a in argv if not a.startswith("--")]
N_POSES = int(argv[0]) if argv else 4

RES_X, RES_Y = 640, 360
FRAMES = 4              # frames per pose
STEP_M = 0.02           # camera advance between frames (2 cm)
if STEP_OVERRIDE is not None:
    STEP_M = float(STEP_OVERRIDE)
EYE_H = 1.6
THRESH = 0.02           # relative luminance change that reads as flicker
GATE_PCT = 2.0
TMP = bpy.app.tempdir

scene = bpy.context.scene


# ------------------------------------------------------------------ ablation
def apply_ablation(name):
    """Switch ONE suspect off on the already-built scene. Everything stays as
    the add-on left it otherwise, so a drop in the score names the cause."""
    ee = scene.eevee
    if name == "atmosphere":
        ob = bpy.data.objects.get("CB Atmosphere")
        if ob:
            ob.hide_render = True
        for attr in ("use_volumetric_shadows",):
            if hasattr(ee, attr):
                setattr(ee, attr, False)
    elif name == "volumetrics":
        # keep the fog object but stop EEVEE marching it
        ob = bpy.data.objects.get("CB Atmosphere")
        if ob:
            ob.hide_render = True
    elif name == "shadows":
        if hasattr(ee, "use_shadows"):
            ee.use_shadows = False
        for li in bpy.data.lights:
            li.use_shadow = False
    elif name == "bevel":
        for ob in bpy.data.objects:
            if ob.type != "MESH":
                continue
            for m in list(ob.modifiers):
                if m.type == "BEVEL":
                    ob.modifiers.remove(m)
    elif name == "specular":
        # kill the glossy response: specular aliasing on wet/rough surfaces is
        # a classic per-frame shimmer that looks exactly like texture flicker
        for mat in bpy.data.materials:
            if not mat.use_nodes:
                continue
            for n in mat.node_tree.nodes:
                if n.type == "BSDF_PRINCIPLED":
                    if "Roughness" in n.inputs:
                        n.inputs["Roughness"].default_value = 1.0
                    for key in ("Specular IOR Level", "Specular"):
                        if key in n.inputs:
                            n.inputs[key].default_value = 0.0
    elif name == "procedural":
        # Mute every procedural texture generator. These are the one class of
        # detail EEVEE cannot mip-map: an image texture gets filtered down as it
        # shrinks, a Brick or Noise node is evaluated analytically per pixel at
        # whatever frequency the shader asks for. Once a brick course or a noise
        # cell lands below one pixel, the value a pixel receives depends on
        # exactly where the sample fell, so it changes every time the camera
        # moves a fraction of a pixel. That reads as the wall crawling.
        for mat in bpy.data.materials:
            if not mat.use_nodes:
                continue
            for n in mat.node_tree.nodes:
                if n.type in ("TEX_BRICK", "TEX_NOISE", "TEX_VORONOI",
                              "TEX_MUSGRAVE", "TEX_WAVE", "TEX_MAGIC",
                              "TEX_CHECKER"):
                    n.mute = True
    elif name == "imagetex":
        for mat in bpy.data.materials:
            if not mat.use_nodes:
                continue
            for n in mat.node_tree.nodes:
                if n.type == "TEX_IMAGE":
                    n.mute = True
    elif name != "none":
        raise SystemExit(f"unknown ablation {name!r}")


def setup():
    scene.render.engine = "BLENDER_EEVEE"
    scene.render.resolution_x, scene.render.resolution_y = RES_X, RES_Y
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.render.image_settings.color_mode = "RGB"
    scene.render.image_settings.color_depth = "16"
    scene.render.film_transparent = False
    scene.view_settings.view_transform = "Standard"
    scene.view_settings.look = "None"
    ee = scene.eevee
    # one sample == what the viewport shows the instant you start moving
    for attr in ("taa_render_samples", "taa_samples"):
        if hasattr(ee, attr):
            setattr(ee, attr, SAMPLES)


def read_exr(path):
    img = bpy.data.images.load(path)
    w, h, ch = img.size[0], img.size[1], img.channels
    buf = np.empty(w * h * ch, dtype=np.float32)
    img.pixels.foreach_get(buf)
    bpy.data.images.remove(img)
    a = buf.reshape(h, w, ch)[..., :3]
    return 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]


def render_lum(path):
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    real = path if os.path.exists(path) else path + ".exr"
    return read_exr(real)


def driver_poses(n):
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
        cl = r["centerline"]
        k = min(len(cl) - 2, len(cl) // 2)
        ax, ay, az = cl[k]
        bx, by, bz = cl[k + 1]
        p0 = Vector((ax, -az, ay + EYE_H))
        p1 = Vector((bx, -bz, by + EYE_H))
        if (p1 - p0).length < 1e-3:
            continue
        d = (p1 - p0).normalized()
        poses.append((p0 - d * 6.0, d, r.get("name") or r["id"]))
    i = 0
    while len(poses) < n:
        a = 2 * math.pi * i / max(1, n)
        i += 1
        poses.append((Vector((60 * math.cos(a), 60 * math.sin(a), EYE_H)),
                      Vector((-math.cos(a), -math.sin(a), 0)), f"ring{i}"))
    return poses[:n]


# ---------------------------------------------------------------------- main
apply_ablation(ABLATE)
setup()

cam_data = bpy.data.cameras.new("CB Temporal")
cam_data.lens = 32.0
cam_data.clip_start, cam_data.clip_end = 0.4, 3000.0
cam = bpy.data.objects.new("CB Temporal", cam_data)
scene.collection.objects.link(cam)
scene.camera = cam

report = {"ablation": ABLATE, "samples": SAMPLES, "step_m": STEP_M,
          "resolution": [RES_X, RES_Y], "poses": []}
tot_px = tot_bad = 0
for pi, (eye, d, label) in enumerate(driver_poses(N_POSES)):
    cam.rotation_euler = (math.pi / 2 - math.asin(max(-1.0, min(1.0, d.z))),
                          0.0, math.atan2(d.y, d.x) - math.pi / 2)
    frames = []
    for fi in range(FRAMES):
        cam.location = eye + d * (STEP_M * fi)
        bpy.context.view_layer.update()
        frames.append(render_lum(os.path.join(TMP, f"tmp_{pi}_{fi}.exr")))
    bad = px = 0
    for a, b in zip(frames, frames[1:]):
        # sky is featureless and uninteresting; score lit surface only
        surf = (a > 1e-4) | (b > 1e-4)
        denom = np.maximum(np.maximum(a, b), 1e-3)
        rel = np.abs(b - a) / denom
        bad += int(np.count_nonzero((rel > THRESH) & surf))
        px += int(np.count_nonzero(surf))
    pct = 100.0 * bad / max(1, px)
    tot_bad += bad
    tot_px += px
    report["poses"].append({"label": label, "unstable_px": bad,
                            "surface_px": px, "unstable_pct": round(pct, 3)})
    print(f"[temporal] pose {pi} {label[:28]:<28} unstable {bad:7d} / {px:7d}"
          f"  = {pct:6.2f} %")
    if SHOTS:
        os.makedirs(SHOTS, exist_ok=True)
        scene.render.image_settings.file_format = "PNG"
        scene.render.filepath = os.path.join(SHOTS, f"{ABLATE}_pose{pi}.png")
        bpy.ops.render.render(write_still=True)
        scene.render.image_settings.file_format = "OPEN_EXR"

pct = 100.0 * tot_bad / max(1, tot_px)
report["unstable_pct"] = round(pct, 3)
print(f"\n[temporal] ablation={ABLATE:<12} samples={SAMPLES}  "
      f"UNSTABLE {pct:.2f} % of surface pixels")
if JSON_OUT:
    json.dump(report, open(JSON_OUT, "w"), indent=1)
if GATE and pct > GATE_PCT:
    print(f"[gate] FAILED: {pct:.2f} % > {GATE_PCT} %")
    sys.exit(1)
