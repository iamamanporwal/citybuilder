"""CityBuilder OSM — build real, game-ready 3D cities from OpenStreetMap data.

Blender extension (4.2+/5.x). UI: 3D-viewport N-panel, tab "CityBuilder".
v0.7: photo-PBR textures, roads v2 (parallel-way merge + osm2streets junctions),
living streets (verge grass/shrubs, forest fill, 3 tree species), buildings v3
(recognizer looks, straight-skeleton roofs, curtain walls, storefronts,
balconies, domes, building:part), church spires + water towers + chimneys,
elevation solve + terrain (flat/hills/real DEM), landmark bridges, street
props, game export (unity_city.json + GLB).
v0.9.8: night windows survive the bake. Two bugs cancelled each other out and
hid both: the emissive bake read Emission COLOUR only and discarded the
node-driven STRENGTH that masks the lit cells, so every texel of a facade
emitted (whole buildings glowing as one slab); and the lit-cell gate itself was
a white-noise hash thresholded at 0.82, which cannot survive being baked to a
2-column x 2-floor tile — the exported city only ever samples FOUR hash values
and none of them clears the threshold, so once the mask was carried correctly
the result was ZERO lit windows citywide. Fixed both: bakelib bakes normalised
RADIANCE (colour x strength, peak handed to KHR_materials_emissive_strength via
emissive_plan), and matlib._lit_cell lights one deterministic cell per 2x2
block (25%) on the same period the baked base colour already repeats on. Grass
and leaf cards are painted at 256 px (was 128). test_bake.py asserts every
emitting material has an emissiveTexture and that the map is a MASK rather than
a lit rectangle.
v0.9.7: performance budgets enforced at export. Bake resolution is now capped
per ROLE as well as by density (bakelib.ROLE_CEILINGS), because a texels-per-
metre target alone sent the 5.2x6.4 m facade tile to 2048 px and PNG/JPEG
decompress to full RGBA on the GPU — ~70 materials x ~3 maps resided as
~1.1 GB of texture VRAM while the FILE was only ~60 MB, which is a 20 FPS
scene in a browser for no visible reason. Resident VRAM is now reported in
textures_manifest.json and in the export operator, and glbaudit gained the
budget rules (draw calls / materials / VRAM, measured against what a camera can
actually see) plus fidelity rules for one-sided alpha-tested foliage, texture
slots that disagree on KHR_texture_transform, and textured primitives with no
UVs. See docs/dart-racer-optimization-plan.md.
v0.9.6: bake resolution derived from a texels-per-metre target, so grass and
terrain are as sharp as props (v0.9.5 fixed 512 px made sharpness depend on
tile size).
v0.9.5: BAKED game export — every procedural material is baked to glTF-safe
image textures (bakelib) with per-face variation carried as COLOR_0
(vertexcolor) and an automatic GLB audit (glbaudit), because Blender's glTF
writer cannot translate a shader graph and silently exports it as white.
"""
import time
import traceback

import bpy

from . import build, export_game, geom, overpass

PRESETS = [
    ("PRAGUE", "Prague — Staré Město", 50.0870, 14.4208, 500),
    ("SF_GG", "San Francisco — Golden Gate", 37.8199, -122.4783, 900),
    ("MANHATTAN", "New York — Midtown", 40.7580, -73.9855, 600),
    ("LONDON", "London — Tower Bridge", 51.5055, -0.0754, 700),
    ("TOKYO", "Tokyo — Shibuya", 35.6595, 139.7005, 600),
]
PRESET_ITEMS = [(p[0], p[1], "") for p in PRESETS] + [("CUSTOM", "Custom", "")]


def _apply_preset(self, context):
    for pid, label, lat, lon, radius in PRESETS:
        if self.preset == pid:
            self.lat, self.lon, self.radius = lat, lon, radius
            self.city_name = label
            break


class CityBuilderProps(bpy.types.PropertyGroup):
    preset: bpy.props.EnumProperty(
        name="Location", items=PRESET_ITEMS, default="PRAGUE", update=_apply_preset)
    city_name: bpy.props.StringProperty(name="City name", default="Prague — Staré Město")
    lat: bpy.props.FloatProperty(name="Latitude", default=50.0870, min=-85, max=85, precision=6)
    lon: bpy.props.FloatProperty(name="Longitude", default=14.4208, min=-180, max=180, precision=6)
    radius: bpy.props.IntProperty(
        name="Radius (m)", default=500, min=100, max=1500,
        description="Half-size of the fetched square")
    terrain_mode: bpy.props.EnumProperty(
        name="Terrain", default="HILLS",
        items=[("FLAT", "Flat", "No relief (fastest, offline-safe)"),
               ("HILLS", "Gentle hills", "Procedural relief, riverbeds carved"),
               ("DEM", "Real elevation", "AWS Terrain Tiles (network; falls back to hills)")])
    quality: bpy.props.EnumProperty(
        name="Quality", default="MED",
        items=[("LOW", "Low", "Coarse terrain, fast"),
               ("MED", "Medium", "Balanced"),
               ("HIGH", "High", "Dense terrain grid")])
    framed: bpy.props.BoolProperty(
        name="Framed roads (curbs + sidewalks)", default=True)
    photo_textures: bpy.props.BoolProperty(
        name="Photo textures (ambientCG CC0)", default=True,
        description="Download photographic PBR textures on first build "
                    "(cached on disk; disable for fully-offline builds)")
    do_buildings: bpy.props.BoolProperty(name="Buildings", default=True)
    do_props: bpy.props.BoolProperty(name="Street props", default=True)
    do_trees: bpy.props.BoolProperty(name="Trees", default=True)
    do_landmarks: bpy.props.BoolProperty(name="Landmark bridges", default=True)
    do_shops: bpy.props.BoolProperty(
        name="Ground-floor shops", default=True,
        description="Shopfronts, signboards, awnings and wall-mounted signage "
                    "at street level, placed from real OSM shop/amenity data "
                    "so retail lands where the city actually has retail")
    do_vegetation: bpy.props.BoolProperty(
        name="Greenery (verges + forests)", default=True,
        description="Roadside grass tufts and shrubs on verges, plus tree "
                    "fill inside forest and park polygons")
    separate_buildings: bpy.props.BoolProperty(
        name="Separate building objects", default=False,
        description="One object per building (hand-editable, slower)")
    seed: bpy.props.IntProperty(name="Seed", default=0, min=0)

    # ---- photoreal pass (v0.9, PLAN §7) ------------------------------------
    lighting: bpy.props.EnumProperty(
        name="Lighting", default="GOLDEN",
        description="Sun/sky rig, atmosphere and view grade",
        items=[("GOLDEN", "Golden hour", "Low warm sun — the showcase look"),
               ("NOON", "Midday", "High sun, crisp shadows, light haze"),
               ("OVERCAST", "Overcast", "Soft shadowless light, heavy haze"),
               ("NIGHT", "Night", "Below-horizon sun; lit windows and lamps"),
               ("NONE", "None (keep scene)", "Do not touch lights or world")])
    atmosphere: bpy.props.BoolProperty(
        name="Atmosphere (fog)", default=True,
        description="Height-falloff haze volume — the depth cue that stops a "
                    "city reading as a tabletop model (costs render time)")
    edge_bevel: bpy.props.BoolProperty(
        name="Edge bevel", default=True,
        description="3 mm bevel on kerbs/walls so hard edges catch a highlight")
    do_decals: bpy.props.BoolProperty(
        name="Road decals", default=True,
        description="Manholes, gullies, patch repairs, crack seams, tyre scuffs")
    wetness: bpy.props.FloatProperty(
        name="Wetness", default=0.0, min=0.0, max=1.0, subtype="FACTOR",
        description="Wet road: puddles and specular sheen. Even a little "
                    "transforms how asphalt reads")
    road_wear: bpy.props.FloatProperty(
        name="Road wear", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
        description="Erosion of lane paint and patchiness of the surface")
    macro_variation: bpy.props.FloatProperty(
        name="Macro variation", default=1.0, min=0.0, max=1.0, subtype="FACTOR",
        description="Large-scale colour break-up that hides texture tiling")


class CITYBUILDER_OT_build(bpy.types.Operator):
    """Fetch OpenStreetMap data and build the city (blocks for 10-60 s)"""
    bl_idname = "citybuilder.build"
    bl_label = "Build City"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        p = context.scene.citybuilder
        if not bpy.app.online_access:
            self.report({"ERROR"}, "Enable Preferences > System > Network > Allow Online Access")
            return {"CANCELLED"}
        wm = context.window_manager
        t0 = time.time()
        wm.progress_begin(0, 100)
        try:
            south, west, north, east = geom.bbox_around(p.lat, p.lon, p.radius)
            wm.progress_update(2)
            elements = overpass.fetch(south, west, north, east,
                                      trees=p.do_trees, props=p.do_props,
                                      shops=p.do_shops)
            to_xy = geom.make_projector(p.lat, p.lon)
            graph = overpass.parse(elements, to_xy,
                                   center={"lat": p.lat, "lon": p.lon,
                                           "radius": p.radius, "name": p.city_name})
            build.clear_city(context)
            counts = build.build_scene(
                context, graph,
                {"radius": p.radius,
                 "terrain_mode": p.terrain_mode.lower(),
                 "quality": p.quality.lower(),
                 "seed": p.seed,
                 "framed": p.framed,
                 "photo_textures": p.photo_textures,
                 "do_buildings": p.do_buildings,
                 "do_props": p.do_props,
                 "do_trees": p.do_trees,
                 "do_landmarks": p.do_landmarks,
                 "do_shops": p.do_shops,
                 "do_vegetation": p.do_vegetation,
                 "separate_buildings": p.separate_buildings,
                 "lighting": p.lighting,
                 "atmosphere": p.atmosphere,
                 "edge_bevel": p.edge_bevel,
                 "do_decals": p.do_decals,
                 "wetness": p.wetness,
                 "road_wear": p.road_wear,
                 "macro_variation": p.macro_variation},
                progress=lambda pct, label: wm.progress_update(int(pct)))
        except Exception as e:
            traceback.print_exc()
            self.report({"ERROR"}, f"Build failed: {e}")
            return {"CANCELLED"}
        finally:
            wm.progress_end()
        self.report(
            {"INFO"},
            f"Built {counts.get('buildings', 0)} buildings, {counts.get('roads', 0)} roads, "
            f"{counts.get('junctions', 0)} junctions, {counts.get('props', 0)} props, "
            f"{counts.get('landmarks', 0)} landmarks, {counts.get('grass_tufts', 0)} tufts, "
            f"{counts.get('spires', 0)} spires in {time.time() - t0:.0f} s")
        return {"FINISHED"}


class CITYBUILDER_OT_clear(bpy.types.Operator):
    """Remove everything the add-on built"""
    bl_idname = "citybuilder.clear"
    bl_label = "Clear City"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        build.clear_city(context)
        return {"FINISHED"}


class CITYBUILDER_PT_panel(bpy.types.Panel):
    bl_label = "CityBuilder OSM"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "CityBuilder"

    def draw(self, context):
        layout = self.layout
        p = context.scene.citybuilder
        layout.prop(p, "preset")
        col = layout.column(align=True)
        col.prop(p, "lat")
        col.prop(p, "lon")
        col.prop(p, "radius")
        layout.prop(p, "terrain_mode")
        layout.prop(p, "quality")
        box = layout.box()
        box.prop(p, "framed")
        box.prop(p, "photo_textures")
        row = box.row()
        row.prop(p, "do_buildings")
        row.prop(p, "do_trees")
        row = box.row()
        row.prop(p, "do_props")
        row.prop(p, "do_landmarks")
        box.prop(p, "do_vegetation")
        box.prop(p, "do_shops")
        box.prop(p, "separate_buildings")

        look = layout.box()
        look.label(text="Look", icon="SHADING_RENDERED")
        look.prop(p, "lighting")
        row = look.row()
        row.prop(p, "atmosphere")
        row.prop(p, "edge_bevel")
        look.prop(p, "do_decals")
        col = look.column(align=True)
        col.prop(p, "wetness", slider=True)
        col.prop(p, "road_wear", slider=True)
        col.prop(p, "macro_variation", slider=True)

        layout.operator("citybuilder.build", icon="MOD_BUILD")
        layout.operator("citybuilder.clear", icon="TRASH")
        layout.separator()
        layout.operator("citybuilder.export_game", icon="EXPORT")
        layout.label(text="Export bakes textures (needed for engines)",
                     icon="TEXTURE")
        layout.label(text="Fetch + build takes 10-60 s", icon="INFO")
        layout.label(text="Data © OSM · Textures: ambientCG (CC0)")


classes = (
    CityBuilderProps,
    CITYBUILDER_OT_build,
    CITYBUILDER_OT_clear,
    CITYBUILDER_PT_panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    export_game.register()
    bpy.types.Scene.citybuilder = bpy.props.PointerProperty(type=CityBuilderProps)


def unregister():
    del bpy.types.Scene.citybuilder
    export_game.unregister()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)