"""lighting.py — sun/sky rig, aerial perspective and view grade (PLAN §7 Tier 0).

The generator can produce a geometrically perfect city and it will still read as
a grey model, because a default Blender scene has no sun, a flat grey world, no
atmosphere and the Standard view transform. This module is the "make it look
photographed" pass, and it is deliberately the cheapest big win in the plugin:

  * **Nishita sky + matched sun.** A physical sky model gives correct sky colour,
    horizon gradient and sun tint for an elevation, and the sun lamp is aligned
    to the sky's own sun so shadows agree with the backdrop. Procedural — no
    HDRI download, so offline builds look identical.
  * **Aerial perspective.** A height-falloff fog volume over the scene. Distance
    haze is most of what makes a city read as kilometres deep instead of a
    tabletop; without it every building is equally crisp and the eye reads
    "model".
  * **View grade.** AgX with a touch of exposure and contrast. Standard clips
    highlights to white and makes sunlit concrete look like paper.

Presets are tuned for the driver camera first (PLAN's north star), aerial second.

Everything is idempotent: re-running replaces the rig rather than stacking it,
and every renderer-version-dependent knob is set behind try/except so a Blender
API change degrades to "slightly worse lighting", never a failed build.
"""
import math

import bpy
from mathutils import Vector

RIG_NAME = "CityBuilder Lighting"
SUN_NAME = "CB Sun"
FOG_NAME = "CB Atmosphere"

# preset -> sun elevation/rotation (deg), sun strength, sky knobs, haze, grade.
#
# `haze` is the optical depth across ONE scene radius, NOT a raw density: a
# fixed density that looks like gentle aerial perspective on a 250 m fixture is
# a white-out on an 800 m city. Density is derived per build in _build_fog.
# Values are deliberately restrained — haze should be a depth cue you notice
# only when it's missing, not a visible effect.
PRESETS = {
    "GOLDEN": dict(
        elevation=17.0, rotation=250.0, sun=6.4, sun_angle=1.2,
        sky_strength=0.45, dust=1.6, ozone=1.2,
        haze=0.16, anisotropy=0.2, fog_tint=(0.72, 0.79, 0.92), exposure=0.05,
        look=("AgX - Punchy", "AgX - Medium High Contrast")),
    "NOON": dict(
        elevation=62.0, rotation=205.0, sun=6.2, sun_angle=0.6,
        sky_strength=0.6, dust=0.6, ozone=1.0,
        haze=0.10, anisotropy=0.15, fog_tint=(0.78, 0.85, 0.95), exposure=-0.1,
        look=("AgX - Medium High Contrast", "AgX - Base Contrast")),
    "OVERCAST": dict(
        elevation=48.0, rotation=200.0, sun=0.8, sun_angle=9.0,
        sky_strength=1.1, dust=6.0, ozone=2.4,
        haze=0.34, anisotropy=0.0, fog_tint=(0.80, 0.82, 0.86), exposure=0.1,
        look=("AgX - Base Contrast",)),
    # Night is NOT "the day preset with the sun switched off": a physical sky
    # model has no night mode (it renders black), and the emissive lamp lenses
    # light nothing on their own — real illumination from them needs light
    # objects, which is Tier 2 work. So night gets a flat dark-blue ambient
    # plus a dim cool "moon" high enough to actually cast, and leans on the
    # lit-window emission the facades already carry.
    "NIGHT": dict(
        elevation=42.0, rotation=290.0, sun=0.35, sun_angle=3.0,
        sky_strength=0.16, sky_color=(0.030, 0.045, 0.085),
        sun_tint=(0.62, 0.74, 1.0), dust=2.0, ozone=1.0,
        haze=0.22, anisotropy=0.1, fog_tint=(0.10, 0.13, 0.22), exposure=0.35,
        look=("AgX - Medium High Contrast", "AgX - Base Contrast")),
}
DEFAULT_PRESET = "GOLDEN"
HAZE_MIN_SPAN = 120.0   # tiny scenes still get a sane density denominator


# The physical sky model has been renamed twice (Nishita → multiple-scattering)
# and its haze property with it (dust_density → aerosol_density), so both the
# enum and every knob are resolved by probing rather than hard-coded.
SKY_TYPES = ("MULTIPLE_SCATTERING", "NISHITA", "SINGLE_SCATTERING",
             "HOSEK_WILKIE", "PREETHAM")


def _set_prop(obj, names, value):
    """Set the first RNA property that exists and accepts `value`."""
    if isinstance(names, str):
        names = (names,)
    for n in names:
        if not hasattr(obj, n):
            continue
        try:
            setattr(obj, n, value)
            return n
        except (TypeError, ValueError, AttributeError):
            continue
    return None


def _pick_enum(node, prop, candidates):
    """Set `prop` to the first candidate this Blender build actually offers."""
    try:
        items = {i.identifier for i in node.bl_rna.properties[prop].enum_items}
    except (KeyError, AttributeError):
        return None
    for c in candidates:
        if c in items:
            try:
                setattr(node, prop, c)
                return c
            except (TypeError, ValueError):
                continue
    return None


def sun_vector(elevation_deg, rotation_deg):
    """Unit vector FROM the scene TOWARD the sun, matching Sky Texture's
    (sun_elevation, sun_rotation) convention."""
    e = math.radians(elevation_deg)
    r = math.radians(rotation_deg)
    return Vector((math.cos(e) * math.cos(r),
                   math.cos(e) * math.sin(r),
                   math.sin(e)))


# ---- world ---------------------------------------------------------------------

def _build_world(scene, cfg):
    """Nishita sky world; returns the Sky Texture node."""
    world = scene.world
    if world is None:
        world = bpy.data.worlds.new("CityBuilder World")
        scene.world = world
    if world.node_tree is None:
        world.use_nodes = True
    nt = world.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputWorld")
    out.location = (400, 0)
    bg = nt.nodes.new("ShaderNodeBackground")
    bg.location = (160, 0)
    bg.inputs["Strength"].default_value = cfg["sky_strength"]
    nt.links.new(bg.outputs["Background"], out.inputs["Surface"])

    sky = nt.nodes.new("ShaderNodeTexSky")
    sky.location = (-160, 0)
    _pick_enum(sky, "sky_type", SKY_TYPES)
    _set_prop(sky, "sun_elevation", math.radians(cfg["elevation"]))
    _set_prop(sky, "sun_rotation", math.radians(cfg["rotation"]))
    _set_prop(sky, ("aerosol_density", "dust_density"), cfg["dust"])
    _set_prop(sky, "ozone_density", cfg["ozone"])
    # the lamp casts the sun; a second disc in the sky would double it
    _set_prop(sky, "sun_disc", False)

    if cfg.get("sky_color"):
        # Flat ambient instead of the sky model (see the NIGHT preset note):
        # a physical sky has no night mode and renders black. The Sky node is
        # still built and configured so callers can read the sun angles off it;
        # it just isn't what lights the scene.
        bg.inputs["Color"].default_value = tuple(cfg["sky_color"]) + (1.0,)
    else:
        nt.links.new(sky.outputs["Color"], bg.inputs["Color"])
    return sky


# ---- sun ------------------------------------------------------------------------

def _build_sun(coll, cfg):
    data = bpy.data.lights.get(SUN_NAME)
    if data is None or data.type != "SUN":
        data = bpy.data.lights.new(SUN_NAME, "SUN")
    data.energy = cfg["sun"]
    # a wider angular diameter = softer shadow edges; overcast wants it huge
    try:
        data.angle = math.radians(cfg["sun_angle"])
    except AttributeError:
        pass
    if cfg.get("sun_tint"):
        data.color = tuple(cfg["sun_tint"])       # moonlight, etc.
    else:
        # warm the low sun; the sky already handles the ambient tint
        e = cfg["elevation"]
        warm = max(0.0, min(1.0, (20.0 - e) / 30.0))
        data.color = (1.0, 1.0 - 0.13 * warm, 1.0 - 0.30 * warm)

    obj = bpy.data.objects.get(SUN_NAME)
    if obj is None or obj.type != "LIGHT":
        obj = bpy.data.objects.new(SUN_NAME, data)
    else:
        obj.data = data
    if obj.name not in coll.objects:
        coll.objects.link(obj)
    d = sun_vector(cfg["elevation"], cfg["rotation"])
    obj.location = d * 500.0
    # the lamp shines along its local −Z, so point −Z back down the sun vector
    obj.rotation_euler = (-d).to_track_quat("-Z", "Y").to_euler()
    return obj


# ---- atmosphere -------------------------------------------------------------------

def _build_fog(coll, cfg, radius):
    """Height-falloff fog box over the scene → aerial perspective.

    A world volume would fog the sky itself; a box keeps the haze in the scene
    where distance cues belong. Density falls off over ~3 storeys above the
    ground so streets sit in it and roofs rise out of it.
    """
    # optical depth across one radius → density (see PRESETS note)
    density = cfg["haze"] / max(HAZE_MIN_SPAN, float(radius))
    cfg["density"] = density
    mesh = bpy.data.meshes.get(FOG_NAME)
    obj = bpy.data.objects.get(FOG_NAME)
    if obj is not None and obj.type == "MESH":
        bpy.data.objects.remove(obj, do_unlink=True)
    if mesh is not None:
        bpy.data.meshes.remove(mesh)
    if density <= 0.0:
        return None

    ext = float(radius) * 1.6
    top, bottom = 320.0, -80.0
    verts = [(-ext, -ext, bottom), (ext, -ext, bottom), (ext, ext, bottom),
             (-ext, ext, bottom), (-ext, -ext, top), (ext, -ext, top),
             (ext, ext, top), (-ext, ext, top)]
    faces = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4),
             (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    mesh = bpy.data.meshes.new(FOG_NAME)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    obj = bpy.data.objects.new(FOG_NAME, mesh)
    coll.objects.link(obj)
    obj.display_type = "WIRE"
    obj.hide_select = True

    mat = bpy.data.materials.get("CB atmosphere")
    if mat is None:
        mat = bpy.data.materials.new("CB atmosphere")
    if mat.node_tree is None:
        mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (300, 0)
    vol = nt.nodes.new("ShaderNodeVolumeScatter")
    vol.location = (60, 0)
    vol.inputs["Color"].default_value = tuple(cfg["fog_tint"]) + (1.0,)
    # forward scattering blooms hard when the camera faces a low sun, so keep
    # it modest — the driver camera does exactly that half the time
    vol.inputs["Anisotropy"].default_value = cfg.get("anisotropy", 0.15)
    nt.links.new(vol.outputs["Volume"], out.inputs["Volume"])

    # density = base * falloff(z): full at ground, ~0 by `top`
    tc = nt.nodes.new("ShaderNodeTexCoord")
    tc.location = (-780, -160)
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    sep.location = (-600, -160)
    nt.links.new(tc.outputs["Generated"], sep.inputs["Vector"])
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.location = (-420, -160)
    ramp.label = "height falloff"
    cr = ramp.color_ramp
    cr.interpolation = "EASE"
    cr.elements[0].position = 0.20   # (Generated z: 0 at bottom, 1 at top)
    cr.elements[0].color = (1, 1, 1, 1)
    cr.elements[1].position = 0.62
    cr.elements[1].color = (0, 0, 0, 1)
    nt.links.new(sep.outputs["Z"], ramp.inputs["Fac"])
    mul = nt.nodes.new("ShaderNodeMath")
    mul.operation = "MULTIPLY"
    mul.location = (-160, -160)
    mul.inputs[1].default_value = density
    nt.links.new(ramp.outputs["Color"], mul.inputs[0])
    nt.links.new(mul.outputs[0], vol.inputs["Density"])

    obj.data.materials.append(mat)
    return obj


# ---- render / view settings ---------------------------------------------------------

def _apply_view(scene, cfg):
    """AgX + a contrast look + exposure.

    Look identifiers are prefixed ("AgX - Punchy") in 4.x/5.x but the RNA enum
    reports nothing useful in background mode, so candidates are tried in order
    rather than validated. Standard/None leaves sunlit concrete looking like
    paper, which is why this is not optional.
    """
    vs = scene.view_settings
    _set_prop(vs, "view_transform", "AgX")
    if getattr(vs, "view_transform", "") != "AgX":
        _set_prop(vs, "view_transform", "Filmic")   # pre-4.0 fallback
    looks = cfg["look"]
    if isinstance(looks, str):
        looks = (looks,)
    for cand in tuple(looks) + ("None",):
        if _set_prop(vs, "look", cand):
            break
    _set_prop(vs, "exposure", cfg["exposure"])


def _apply_eevee(scene):
    """Turn on the EEVEE features that matter and cost little."""
    ee = getattr(scene, "eevee", None)
    if ee is None:
        return
    for attr, value in (
            ("use_raytracing", True),        # EEVEE Next: SSGI + reflections
            ("use_shadows", True),
            ("use_volumetric_shadows", True),
            ("shadow_ray_count", 2),
            ("shadow_step_count", 6),
            ("volumetric_start", 0.5),
            ("volumetric_end", 4000.0),
            ("volumetric_tile_size", "4"),
            ("taa_render_samples", 64),
            ("taa_samples", 16),
            ("use_gtao", True),              # legacy EEVEE only
            ("gtao_distance", 4.0),
            ("use_bloom", True),             # legacy EEVEE only
    ):
        try:
            setattr(ee, attr, value)
        except (AttributeError, TypeError):
            pass


# ---- public entry ------------------------------------------------------------------

def clear(scene=None):
    """Remove the rig (objects + collection); leaves view settings alone."""
    coll = bpy.data.collections.get(RIG_NAME)
    if coll is None:
        return
    for obj in list(coll.objects):
        data = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        if isinstance(data, bpy.types.Mesh) and data.users == 0:
            bpy.data.meshes.remove(data)
    bpy.data.collections.remove(coll)


def apply(context, preset=DEFAULT_PRESET, radius=500.0, fog=True,
          sun_elevation=None, sun_rotation=None):
    """Build (or rebuild) the lighting rig. Returns the resolved config.

    preset: one of PRESETS. sun_elevation/sun_rotation override the preset's
    sun in degrees (elevation above the horizon, rotation about the zenith).
    fog=False skips the atmosphere volume (much faster EEVEE previews).
    """
    scene = context.scene
    cfg = dict(PRESETS.get(str(preset).upper(), PRESETS[DEFAULT_PRESET]))
    if sun_elevation is not None:
        cfg["elevation"] = float(sun_elevation)
    if sun_rotation is not None:
        cfg["rotation"] = float(sun_rotation)
    if not fog:
        cfg["haze"] = 0.0
    cfg["density"] = 0.0

    clear(scene)
    coll = bpy.data.collections.new(RIG_NAME)
    scene.collection.children.link(coll)

    _build_world(scene, cfg)
    _build_sun(coll, cfg)
    _build_fog(coll, cfg, radius)
    _apply_view(scene, cfg)
    _apply_eevee(scene)
    try:
        # background runs never evaluate the depsgraph on their own, so
        # matrix_world would still be identity for anything read back here
        context.view_layer.update()
    except (AttributeError, RuntimeError):
        pass
    return cfg


# ============================================================================
# Self-test — blender --background --factory-startup --python lighting.py
# ============================================================================
if __name__ == "__main__":
    ctx = bpy.context

    # sun vector convention: straight up at 90°, +X at (0°, 0°)
    up = sun_vector(90.0, 0.0)
    assert abs(up.z - 1.0) < 1e-6 and abs(up.x) < 1e-6, up
    east = sun_vector(0.0, 0.0)
    assert abs(east.x - 1.0) < 1e-6 and abs(east.z) < 1e-6, east
    north = sun_vector(0.0, 90.0)
    assert abs(north.y - 1.0) < 1e-6, north

    for name in PRESETS:
        cfg = apply(ctx, name, radius=400.0)
        coll = bpy.data.collections[RIG_NAME]

        sun = bpy.data.objects[SUN_NAME]
        assert sun.name in coll.objects, name
        assert abs(sun.data.energy - cfg["sun"]) < 1e-6
        # the lamp must shine ALONG −sun_vector (i.e. down onto the city).
        # Read the euler, not matrix_world: the latter needs a depsgraph pass.
        want = -sun_vector(cfg["elevation"], cfg["rotation"])
        got = sun.rotation_euler.to_quaternion() @ Vector((0.0, 0.0, -1.0))
        assert (got - want).length < 1e-5, (name, got, want)
        assert sun.location.normalized().dot(-want) > 0.999, "sun behind the city"

        sky = next(n for n in ctx.scene.world.node_tree.nodes
                   if n.type == "TEX_SKY")
        assert sky.sky_type in SKY_TYPES, sky.sky_type
        assert abs(sky.sun_elevation - math.radians(cfg["elevation"])) < 1e-6, \
            (name, sky.sky_type, sky.sun_elevation)
        assert abs(sky.sun_rotation - math.radians(cfg["rotation"])) < 1e-6
        assert sky.sun_disc is False, "sun disc + sun lamp = two suns"
        haze = getattr(sky, "aerosol_density", getattr(sky, "dust_density", None))
        assert haze is not None and abs(haze - cfg["dust"]) < 1e-5, haze
        bgn = next(n for n in ctx.scene.world.node_tree.nodes
                   if n.type == "BACKGROUND")
        if cfg.get("sky_color"):
            # flat ambient: the physical sky model renders black at night
            assert not bgn.inputs["Color"].is_linked, name
            got = tuple(bgn.inputs["Color"].default_value)[:3]
            assert all(abs(a - b) < 1e-6            # float32 sockets
                       for a, b in zip(got, cfg["sky_color"])), (name, got)
            assert cfg.get("sun_tint"), f"{name}: night needs a tinted moon"
            assert cfg["elevation"] > 0.0, \
                f"{name}: a sun below the horizon casts nothing"
        else:
            assert bgn.inputs["Color"].is_linked, name
        if cfg.get("sun_tint"):
            assert all(abs(a - b) < 1e-6
                       for a, b in zip(tuple(sun.data.color), cfg["sun_tint"]))

        fogobj = bpy.data.objects.get(FOG_NAME)
        assert fogobj is not None, f"{name}: no atmosphere"
        assert fogobj.data.materials[0].node_tree.nodes  # volume graph built
        vol = next(n for n in fogobj.data.materials[0].node_tree.nodes
                   if n.type == "VOLUME_SCATTER")
        assert vol.inputs["Density"].is_linked, "fog density not height-driven"
        # density is an optical depth per radius, so the haze reads the same on
        # a 250 m fixture and an 800 m city instead of whiting the big one out
        mul = vol.inputs["Density"].links[0].from_node
        assert abs(mul.inputs[1].default_value
                   - cfg["haze"] / 400.0) < 1e-9, mul.inputs[1].default_value
        assert cfg["haze"] <= 0.4, f"{name}: haze is a depth cue, not weather"
        # box must cover the scene
        xs = [v.co.x for v in fogobj.data.vertices]
        assert max(xs) >= 400.0 * 1.5, max(xs)

        vs = ctx.scene.view_settings
        assert vs.view_transform in ("AgX", "Filmic")
        # a contrast look must have stuck — "None" means every candidate was
        # rejected and the render will come out flat
        assert vs.look != "None", f"{name}: no AgX look applied ({vs.look})"
        assert abs(vs.exposure - cfg["exposure"]) < 1e-5, vs.exposure
        print(f"  {name:8s} sun {cfg['elevation']:+5.1f}° e={cfg['sun']:.2f} "
              f"haze={cfg['haze']:.2f} (density {cfg['density']:.6f}) "
              f"exposure={cfg['exposure']:+.2f}")

    # overrides
    cfg = apply(ctx, "NOON", radius=200.0, sun_elevation=30.0, sun_rotation=10.0)
    assert cfg["elevation"] == 30.0 and cfg["rotation"] == 10.0
    sky = next(n for n in ctx.scene.world.node_tree.nodes if n.type == "TEX_SKY")
    assert abs(sky.sun_rotation - math.radians(10.0)) < 1e-6

    # fog=False builds no volume; rig is idempotent (no stacking)
    apply(ctx, "NOON", radius=200.0, fog=False)
    assert bpy.data.objects.get(FOG_NAME) is None
    n_before = len(bpy.data.objects)
    apply(ctx, "GOLDEN", radius=200.0)
    apply(ctx, "GOLDEN", radius=200.0)
    apply(ctx, "GOLDEN", radius=200.0)
    assert len(bpy.data.objects) <= n_before + 2, "rig stacked on rebuild"
    # exactly one CB sun, however many times apply() ran. (Lights the USER put
    # in the scene are deliberately left alone — this rig only owns its own.)
    assert len([o for o in bpy.data.objects
                if o.name.startswith(SUN_NAME)]) == 1
    assert len([o for o in bpy.data.objects
                if o.name.startswith(FOG_NAME)]) == 1

    # unknown preset falls back rather than raising
    assert apply(ctx, "NOT_A_PRESET", radius=100.0)["elevation"] == \
        PRESETS[DEFAULT_PRESET]["elevation"]

    clear(ctx.scene)
    assert bpy.data.collections.get(RIG_NAME) is None
    assert bpy.data.objects.get(SUN_NAME) is None
    print(f"lighting.py self-test OK — {len(PRESETS)} presets on Blender "
          f"{bpy.app.version_string}")
