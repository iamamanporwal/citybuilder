# CityBuilder OSM v0.5 "production" — Module Contracts

Target: AAA-looking game city from the driver's camera. Not a digital twin — plausible,
clean, editable. This file is the integration contract; every module is built against it.

## Architecture rule

**Only `build.py`, `matlib.py`, `export_game.py`, `bakelib.py`, `vertexcolor.py`, `__init__.py` may import `bpy`.**  `bakelib` and `vertexcolor` each keep their tables and maths above the `bpy` guard, so `python3 bakelib.py` / `python3 vertexcolor.py` self-test without Blender. `glbaudit.py` is pure stdlib and imports no `bpy` at all.
Every other module is pure Python (stdlib + `geom.py`) and emits `MeshData`, so it can be
developed and tested with plain `python3`.

## Core data contracts

### MeshData (what every generator returns)

```python
MeshData = {
    "verts": [(x, y, z), ...],          # metres; X=east, Y=north, Z=up
    "faces": [[i0, i1, i2, ...], ...],  # ngons ok; CCW seen from outside/+Z
    "mats":  ["asphalt", ...],          # material KEY per face (len == len(faces))
    "uvs":   [[(u, v), ...], ...] | None,  # per-face per-corner, aligned with faces
    "attrs": {"tint": [float per face]} | {},  # per-face float attrs (shader variation)
}
```

Helpers in `geom.py`: `new_meshdata()`, `merge_meshdata(dst, src)`, `add_prism(md, ring, z0, z1, mat, holes=None)`.
`build.py` converts MeshData → bpy mesh: material slots created per unique key from
`matlib.MATERIALS`, uvs → "UVMap" layer, attrs → per-face float attributes.

### Graph v2 (output of `overpass.parse`)

```python
{
  "buildings": [{"ring", "holes": [rings], "height", "min_height": 0.0, "levels",
                 "roof_shape": "flat|gabled|hipped|pyramidal|skillion|dome|auto",
                 "roof_height": float|None, "kind": "residential|commercial|industrial|church|auto",
                 "id", "name": str|None}],
  "roads":     [{"class", "width", "lanes", "oneway": bool, "pts": [(x,y)],
                 "node_ids": [int], "bridge": bool, "layer": int, "id",
                 "elev": [z per pt] | None}],            # elev filled by elevation solve
  "rails":     [{"pts", "node_ids", "bridge", "id"}],
  "areas":     [{"kind": "water|park|grass|forest|sand|plaza", "ring", "holes": [rings]}],
  "trees":     [{"pos", "id"}],
  "props":     [{"kind": "lamp|signal|bus_stop|crossing|stop", "pos", "id"}],
  "center":    {"lat", "lon", "radius"},
}
```

### ElevationField

`elevation.build_field(...)` returns an object with `.sample(x, y) -> z` (metres) and
`.mode` (`"flat"|"hills"|"dem"`). All consumers (roads solve, terrain grid, building
seating, prop seating) sample the SAME field — one source of truth (terrain-system rule).

## Modules and owners

| File | Pure? | Contract |
|---|---|---|
| `geom.py` | ✅ | (exists) + `add_prism`, meshdata helpers, `tessellate(outer, holes)` ear-clip with hole bridging, spatial grid index class |
| `roadnet.py` | ✅ | `build_network(roads) -> Network`: junction detection by shared OSM node ids (fallback: coord key), cluster junctions < 12 m apart (§15), trim incident roads back from junction, per-junction pad polygon from incident cross-section corners + convex hull; returns `{junctions: [{center, z, pad_ring, incident}], segments: [trimmed roads]}` |
| `elevation.py` | ✅* | AWS terrarium DEM fetch (z14-15, stdlib PNG decode) + fBm hills fallback + `solve_road_elevations(network, field)`: one height per junction, grade clamp per class, smoothing passes, bridge decks linear + min 5.5 m clearance, densify long segments (*urllib only) |
| `profile.py` | ✅ | `sweep_road(pts, elevs, cls, width, opts) -> MeshData`: framed cross-section (asphalt+gutter+curb+verge+sidewalk per class), crown camber, along-length UV (v = metres), end-caps at junction trims; `markings(pts, elevs, cls, width, lanes, oneway) -> MeshData` (geometry strips: centre dash 3 m/9 m gap 0.12 m wide, edge lines 0.10 m, worn-white) |
| `junctions.py` | ✅ | `build_junction(j) -> MeshData`: pad polygon (asphalt) + curb ring segments between road mouths + crosswalk zebra strips across each mouth (0.5 m bars, 0.4 m gap) + sidewalk corner fills |
| `terrain.py` | ✅ | `build_terrain(field, radius, network, areas, quality) -> MeshData`: grid (2/4/8 m), vertices blended flat under road corridors (falloff 1.5×width), water areas depressed −1.5 m, splat by slope stored in `attrs["rock"]` |
| `roofs.py` | ✅ | `build_building(b, base_z) -> MeshData`: walls with courtyard holes (tessellated floors/ceilings), roof by shape: flat+parapet (h≥12 m), gabled (rect-fit ridge), hipped (straight-skeleton if vendored lib ok, else inset-ridge approximation), pyramidal; facade UV: u = metres along wall, v = metres up (shader window grid depends on this); per-building `tint` attr from hash |
| `props_gen.py` | ✅ | Parametric templates (lamp 6 m single+double arm, traffic light, bus shelter, bench, hydrant, EU/US sign posts) as MeshData + `place_props(graph, network, field) -> [{template, pos, rot_z, scale}]`: curbside offset = half-width + 0.8 m, lamp spacing 28 m on ≥ tertiary, signals at junction corners of ≥ secondary×secondary |
| `landmarks_gen.py` | ✅ | Suspension bridge (towers+parabolic main cables+hangers+deck) & stone arch bridge from tagged bridge ways ≥ 120 m over water; proportions per spec doc |
| `matlib.py` | bpy | `MATERIALS` registry: key → builder. Procedural node materials: asphalt (wear noise, darker centre seam), marking-white/yellow (rough 0.6), curb concrete, sidewalk pavers (brick tex), facade (window grid from UV metres: floor 3.2 m, window 1.5×1.2 m, lit windows = one cell per 2×2 block via `_lit_cell`, dimmed by tint attr — a white-noise gate cannot survive being baked to a 4-cell tile), glass, water (glossy+wave bump), grass/forest floor, terrain (grass/rock slope splat via attrs), metal, wood |
| `export_game.py` | bpy | Operator: export `city.glb` (or per-category GLBs) + `unity_city.json` manifest matching the app contract (origin lat/lon, bounds, semantics per object, spawn points on roads), Y-up handled by glTF exporter. Bakes + swaps glTF-safe materials around the GLB write, then restores them (non-destructive — pinned by `test_bake.py`) |
| `bakelib.py` | bpy (tables/maths pure) | Bake a procedural material to metre-true tile textures (`basecolor`/`orm`/`normal`/`emissive`), rebuild it as a glTF-native Principled, disk cache keyed by (material, look stamp, resolution, `BAKE_FORMAT`); `ensure_uvs`, `swap_materials`/`restore_materials`, `textures_manifest.json`. Two invariants the tile bake lives or dies by: the bake plane unwraps to **UV 0..1** (the only region an image covers) with the metres restored inside the material by `_remap_uv_to_metres`, and `emissive` holds **radiance = colour × strength** normalised by its peak (`emissive_plan`), because glTF has no strength map and a colour-only bake makes every texel of a facade emit |
| `vertexcolor.py` | bpy (maths pure) | Per-face shader variation → `COLOR_0` (facade palette ratio, foliage lush/dry, ~80 m macro field, wheel-path wear) |
| `glbaudit.py` | none (pure stdlib) | Read a GLB and audit it: white/untextured materials, missing TEXCOORD_0/NORMAL, compression and texture-format warnings. Used as the export gate and by `tools/inspect_glb.py` |
| `build.py` | bpy | Orchestrator: graph→network→elevation→terrain→meshes→objects/collections; wm.progress updates |
| `__init__.py` | bpy | UI v2: location presets dropdown, terrain mode (Flat/Hills/Real DEM), quality (Low/Med/High), feature toggles, seed, Build/Clear/Export |

## Testing rule

Every pure module ships `if __name__ == "__main__":` self-tests (asserts on vert counts,
manifold-ness where relevant, no NaNs, UV ranges) runnable with `python3 modulename.py`.
Integration: `test_headless.py` matrix — Prague (flat, dense old town), San Francisco
Golden Gate 37.8199,-122.4783 (suspension bridge + water + hills, DEM), and a hills-mode
run; each asserts counts and renders a PNG including a **road-level camera** (1.4 m above
a road point — the game's angle).

## Material keys (fixed vocabulary)

`asphalt, asphalt_old, marking_white, marking_yellow, curb, sidewalk, paver, gravel,
building_wall, building_glass, roof_flat, roof_tile, roof_metal, water, grass, forest_floor,
sand, terrain, bark, leaves, metal, metal_dark, wood, concrete, stone`

---

# v0.5 Inter-module interfaces (authoritative — agents implement EXACTLY these)

Node key everywhere: `node_key(p) = f"{round(p[0]*2)},{round(p[1]*2)}"` (half-metre snap).
Roads are referenced by index `road_idx` into `graph["roads"]` (stable order).

## elevation.py

```python
build_field(mode, radius, water_areas, seed=0, center_lat=None, center_lon=None,
            to_xy=None) -> Field
# mode: "flat" | "hills" | "dem"
# water_areas: [{"ring": [(x,y)], "holes": [rings]}] — rendered water only
# Field.sample(x, y) -> z  (conforms to specs/elevation-terrain.md §C: riverbed −3.0,
#   shore −0.85, valley 150 m, relief fbm amp 2.6 wavelength 230 3 octaves — in hills
#   mode; dem mode replaces fbm with terrarium DEM but KEEPS water compositing;
#   flat mode: fbm term = 0, water compositing still applies)
# Field.mode; Field.base_sample(x, y) -> z  (same as sample — the NATURAL field;
#   conform lives in terrain.py)

solve(roads, field) -> Solve
# Implements specs/elevation-terrain.md §A (two-pass Gauss-Seidel) + §B (clustering).
# roads: graph["roads"] dicts (uses pts, class, width, bridge, layer, and "tunnel" key
#   if present). Solve attributes:
#   .node_z: {canonical_key: z}
#   .alias:  {raw_key: canonical_key}
#   .key_of(pt) -> canonical key (alias applied)
#   .z_at(pt) -> float (0 if unknown)
#   .profile(road_idx, cum) -> [z]   # cum = geom.arc_lengths(pts) of THAT road's pts
#   .internal: set(road_idx)
#   .clusters: {canonical: [member keys]}
#   .stats: {"iterations": int, "converged": bool, "clusters": int}
```

## roadnet.py

```python
build_network(roads, solve, framed=True) -> {"segments": [SegDesc], "junctions": [JunctionDesc]}

SegDesc = {
  "road_idx", "cls", "width", "lanes", "oneway", "bridge", "layer", "name", "surface",
  "pts": [(x,y)],   # trimmed at junction ends, then densified (max step 8 m; bridges always)
  "elev": [z],      # solve.profile sampled on the FINAL pts
  "j_start": int|None, "j_end": int|None,   # index into junctions list
  "internal": bool,  # solve.internal roads → emit no ribbon
}

JunctionDesc = {
  "center": (x,y),        # mean of member node positions
  "z": float,             # solve node height
  "radius": float,        # 0.58 * max incident width
  "arms": [{"p": (x,y),   # trimmed mouth point ON the segment centerline
            "dir": (dx,dy),  # unit vector pointing AWAY from the junction
            "width", "cls", "seg_idx": int, "end": 0|1,
            "crosswalk": bool,      # cls != motorway and width >= 5
            "curb_w", "foot_w",     # profile.frame_widths for this arm's class
            "z": float}],           # ribbon surface height AT the mouth
  "degree": int,
}

# Rules: junction = canonical node with degree >= 3, or any cluster; degree-2 nodes are
# junctions ONLY if NOT a pass-through joint (pass-through: dot(dirA, dirB) <= −0.866 and
# width ratio <= 1.35 → no junction, no trim). Dead ends: no trim.
#
# Trim distance from node center (v0.8 — frame-aware, PLAN §4.1):
#   base   = max(radius * 0.72, arm width * 0.55)          ("Lego rule")
#            clusters: centroid→member distance + 0.4 + arm width * 0.55
#   wedge  = for each CCW-adjacent arm pair (a, b), intersect a's LEFT frame edge with
#            b's RIGHT frame edge, both offset by profile.frame_half(); each arm takes
#            its own intersection distance + FRAME_CLEAR 0.15. Near-parallel pairs
#            (|dir_a × dir_b| < 0.12) are through pairs and contribute nothing.
#            Capped at SKEW_TRIM_CAP 2.8 × the wider frame half. Cluster-internal
#            edges are excluded from the CCW walk (they render no ribbon).
#   trim   = max(base, wedge + centroid offset)
#   Short blocks: if less than MIN_KEEP 2.5 m of ribbon would survive, scale the
#   wedge SURPLUS back (never below base) so blocks don't vanish into holes.
#   framed=False → frame_half is the carriageway half, i.e. the pre-v0.8 behaviour.
# If a segment is shorter than its total trims, mark internal (pad covers it).
```

## profile.py

```python
frame_widths(cls, surface=None, framed=True, bridge=False) -> (curbW, vergeW, footW)
frame_half(width, cls, surface=None, framed=True, bridge=False, at_junction=True) -> m
# THE authority on how much ground a finished road occupies: half + 0.05 reveal + curb
# (+ tree-lawn, dropped when at_junction since §2 tapers it to 0 at a mouth) + footpath.
# Frameless classes / bridges / framed=False → just the carriageway half. Consumed by
# roadnet (junction trims), junctions (corner band widths) and build (pavement mask,
# verge inset) so all four agree on one number.

sweep_road(seg: SegDesc, opts=None) -> MeshData
# Framed cross-section per specs/framed-roads.md §1–2, §6–7: asphalt (with crown 2%,
# superelevation, 6 m end fade), 0.05 reveal, curb (top +0.16, faces down to −0.35),
# tree-lawn (+0.04), footpath (+0.16), outer skirt. Frameless classes: asphalt +
# side skirts only. Bridge segs: no frame; deck slab (thickness 0.7) + fascia walls +
# parapets (1.05 m) instead. UVs: v = metres along, u = metres across strip.
# Materials: asphalt|asphalt_old (surface=cobble → paver), curb, grass (lawn),
# sidewalk (footpath), concrete (skirts/fascia).

lane_count(seg) -> int
lane_boundaries(seg) -> [lateral metres from the centreline]
# v0.9 lane graph. lane_count trusts the OSM `lanes` tag only as far as the
# asphalt allows: min(tagged or width/LANE_W, width // LANE_MIN_W 2.6, LANE_MAX 8)
# — `lanes=6` on a 5 m residential street is common and used to be believed.
# Boundaries EXCLUDE the carriageway edges and the centreline: a oneway divides
# the whole width into n lanes, a two-way divides each half into n//2, so the
# centre always lands on 0 and the pattern stays symmetric.

markings(seg: SegDesc) -> MeshData
# Per specs/framed-roads.md §4 at +0.055 above surface: centre dashed 3/9 m 0.16 wide
# (or double-solid ±0.18 × 0.12 for primary/trunk/motorway), lane lines for oneway
# multi-lane, edge lines 0.10 for motorway/trunk. Stop lines for trunk/primary/
# secondary/tertiary arms handled in junctions.py. mats: marking_white|marking_yellow.

bridge_piers(seg: SegDesc, ground_z) -> MeshData
# ground_z: callable (x,y)->z. Piers every ~24 m where deck − ground > 3.5 m:
# rectangular column (0.45×width·0.5) from ground−1 to deck−0.7. mat: concrete.
```

## junctions.py

```python
build_junction(j: JunctionDesc) -> MeshData     # v0.8 junction kit, PLAN §4.1

pad_plane(j) -> f(x, y) -> z
# Least-squares plane through the arm mouth heights (arm["z"]), re-centred on their
# mean, gradient clamped to 12 %. < 3 arms fit exactly; no arm heights → flat j["z"].
# EVERY height below is relative to this plane, not to a flat disc.

pad_layout(j) -> {"ring", "spans", "wedges", "arms"}
# arms sorted CCW by bearing. ring = per arm [right mouth corner, left mouth corner]
# then that corner's points, where a mouth corner is p ∓ perp(dir)·(width/2 + 0.05) —
# the +0.05 is profile.REVEAL_W so the pad edge IS the ribbon's curb face.
# Corner points = the osm2streets wedge (a's LEFT edge × b's RIGHT edge; None for a
# through pair → straight edge) filleted with radius clamp(0.42·min(width), 1.2, 6)
# over 5 bezier segs. Mouth corners are never filleted (the ribbon butts against them).
# A 4-way therefore yields a PLUS with rounded inner corners, not a hull blob.
# spans[k] = the polyline from arms[k]'s LEFT mouth corner to arms[k+1]'s RIGHT one.
# wedges[k] = the raw (unfilleted) corner point, for marking throat depth.
# < 2 arms, or a walk that self-crosses (area <= 0) → rounded octagon fallback.

# Pad: tessellate ring at plane + 0.015, planar world UVs, mat asphalt_old.
# Corner bands: each span offset OUTWARD (right of the CCW span) by curb_w, then by
# curb_w + foot_w, both lerped along the span from arm a's profile.frame_widths to
# arm b's — so both ends meet their ribbon exactly. Emit: kerb face (pad→+0.16, mat
# curb), kerb top (mat curb), footpath (mat sidewalk), outer skirt down to −0.35 (mat
# concrete). Two frameless arms (curb_w = foot_w = 0) → bare pad, no bands.
# Markings ride the SAME plane at +0.07 and sit INSIDE the pad (negative station from
# the mouth), sized to the arm's throat depth = distance from the mouth to the nearest
# flanking raw wedge:
#   stop bar   — trunk/primary/secondary/tertiary, centre 0.38 m in, 0.6 thick,
#                quarter-width on the driving side (−perp, right-hand traffic),
#                needs depth >= 0.9
#   crosswalk  — arm.crosswalk only; band length min(2.2, depth − 1.0), placed just
#                past the stop bar (STOP_ZONE 0.75); stripes max(3, floor((w−2)/1.6))
#                at pitch 1.6, each 0.8 wide; skipped when the band would be < 1.2 m
```

## terrain.py

```python
build_terrain(field, radius, corridors, quality, sink=0.0) -> MeshData
make_conform_sampler(field, corridors, sink=0.0) -> f(x, y) -> z
# corridors: [{"pts", "elev", "half", "pave": 4.0}] from non-bridge non-internal SegDescs,
# PLUS one degenerate disc per junction (pts = [center, center], half = arm reach + 1,
# pave 2) — the pad is wider than any of its arms' corridors.
# Grid cell by quality: high 4, med 6, low 10 (m); extent ±radius*1.25.
# Vertex z = conform(field.sample) per specs §C road-conform (SHOULDER 14, cubic
# smoothstep, largest-w wins) MINUS sink·w. build.py passes ROAD_SINK 0.18: conforming
# to exactly the road elevation left ground and asphalt edge coplanar (the crown is 0 at
# the kerbs) and that z-fight is the on-road texture flicker. The road skirt runs to
# −0.35, so the sink never shows; it fades out with the same shoulder weight.
# attrs["rock"] per face = clamp(slope/0.7, 0, 1).
# mat terrain. Skip faces fully inside water rings is NOT needed (riverbed shows through).
```

## roofs.py

```python
build_building(b, base_z) -> MeshData
# b: graph["buildings"] dict. Walls from base_z − 0.4 (BASE_SINK) to base_z + height,
# courtyard holes honoured (geom.add_prism). Roof at top by shape:
#   flat (default h≥12 or roof_shape=flat): cap + parapet 0.5 h × 0.3 w if h≥12,
#     else plain cap + cornice band (0.7 h, 0.4 overhang) — mat roof_flat
#   gabled (roof_shape=gabled, or auto: h<12, 4–6 vert quasi-rect footprint):
#     ridge along longest axis, roof_height = tag or 0.35*min(w,10) — mat roof_tile,
#     gable end walls mat building_wall
#   hipped: like gabled but ridge shrunk 30% from both ends, hip planes — roof_tile
#   pyramidal: centroid peak — roof_tile
# Complex/concave footprints always fall back to flat. Facade UVs: u = metres along
# wall loop, v = metres up FROM BASE. attrs["tint"] = geom.hash01(b["id"]) on all faces.
# mats: building_wall walls, roof_* roofs.
```

## decals.py  (v0.9, pure)

```python
build_decals(seg: SegDesc) -> MeshData
# Road-surface detail scattered on one carriageway: manhole covers (12-gon,
# r 0.32), gutter gullies (0.45x0.30 at the kerb), trench reinstatements
# (mat road_patch), tarred crack seams (mat tar_seam, full width, slightly
# skewed), braking rubber in the wheel paths (mat tyre_scuff).
# Placement: deterministic FNV-1a hash of (road_idx, kind, index) at a mean
# spacing per kind with a per-station accept rate, so density reads irregular.
# Skipped for: internal/bridge segs, classes outside DECAL_CLASSES (paths,
# service, pedestrian), paver/cobble surfaces, segments < 14 m, and within
# JUNCTION_CLEAR 1.5 m of a trimmed mouth.
# Height: every vertex goes through the SAME crown/superelevation formula as
# profile._surf_z (positive-LEFT laterals — a mirrored convention looks perfect
# on straights and floats edge decals on curves), + DECAL_LIFT 0.022, which is
# below profile.Y_MARK 0.055 so paint always wins an overlap.
# UVs are metres from each decal's centre, so materials are metre-true.
```

## lighting.py  (v0.9, bpy)

```python
apply(context, preset="GOLDEN", radius=500, fog=True,
      sun_elevation=None, sun_rotation=None) -> cfg
clear(scene=None)
sun_vector(elevation_deg, rotation_deg) -> Vector   # scene → sun
# Rebuilds (never stacks) collection "CityBuilder Lighting":
#   world  — Sky Texture, physical model, sun_disc OFF (the lamp is the sun)
#   sun    — SUN lamp whose local −Z is −sun_vector, warmed as elevation drops
#   fog    — box (radius*1.6, z −80..320) with a Volume Scatter whose density
#            is height-ramped via Generated z (full at ground, 0 by ~168 m)
#   view   — AgX + a contrast look + exposure; EEVEE raytracing/shadow/volume
# `haze` in PRESETS is OPTICAL DEPTH ACROSS ONE RADIUS, not density:
# density = haze / max(120, radius). A fixed density tuned on a 250 m fixture
# white-outs an 800 m city.
# Presets: GOLDEN | NOON | OVERCAST | NIGHT. Every sky/EEVEE knob is probed
# (Blender 5.2 renamed NISHITA → MULTIPLE_SCATTERING and dust_ → aerosol_
# density), so an API change degrades the look, never the build.
```

## matlib.py — global look dials  (v0.9)

```python
set_look(wetness=, macro=, wear=) -> dict     # each clamped 0..1
look_key() -> str                             # stamp stored on mat["cb_look"]
# These change the node GRAPH, so get() rebuilds a cached material whose stamp
# differs — otherwise moving a slider and rebuilding renders the old look.
#   wetness  puddle mask (low-freq noise, floods wider as it rises) → roughness
#            0.055 + albedo x0.55, damp sheen elsewhere, IOR 1.42
#   macro    ~80 m brightness field multiplied onto every ground albedo; hides
#            the texture repeat at the grazing angles a driver camera uses
#   wear     scales paint erosion (max 45 % of the line blended to asphalt)
# Ground keys MUST carry `rough_min` in _PHOTO_SPECS: a photo roughness map dips
# below 0.5, and a near-horizontal band at 1.6 m is all grazing angle, so the
# surface Fresnel-mirrors the sky (the tree-lawn rendered as a white stripe).
# The self-test fails if any ground key ships without one.
```

## props_gen.py

```python
TEMPLATES: {name: () -> MeshData}   # built at origin, +Y forward, z=0 ground:
# "lamp" (pole 7.4, arm 2.2 @7.3, head box, mat metal_dark + emissive head separate mat
#   "lamp_head"), "signal" (pole 4.6, head 0.34×0.26×1.0 @4.4, 3 lenses), "stop_sign",
#   "give_way", "speed_sign", "bus_stop" (shelter 3×1.4×2.5), "bench", "tree" (existing
#   style: trunk+icosphere, mats bark/leaves), "shrub" (icosphere r0.8 @0.56)

place_props(graph, network, road_z, ground_z, opts) -> [Placement]
# Placement = {"template": str, "pos": (x,y,z), "rot_z": float, "scale": float}
# road_z(seg, station) -> z along a SegDesc; ground_z(x,y) -> terrain z.
# Rules per specs/export-landmarks-props.md §C: OSM lamps/signals curb-pushed
# (offset half+0.7, elevation from road if within half+8); generated lamps spacing 30 m
# alternating sides offset half+1.1 (bridge half−0.55, width≥8) on classes primary..
# living_street+trunk, jitter ±3 m, reject within 8 m of another lamp or inside any
# carriageway (use geom.SpatialGrid); signals at junction arms of secondary+ crossings;
# trees from graph + verge tufts NOT here (vegetation optional later). Deterministic
# via geom.hash01(id-ish ints). Global cap: lamps 3000, others 1000 each.
```

## landmarks_gen.py

```python
detect(roads) -> [{"kind": "suspension"|"arch", "road_idxs": [..], "color": hex|None,
                   "towers": bool}]
# structure tag / name regex / wikidata per specs §B; chain contiguous bridge segments
# of same road name/class (join tolerance 45 m).
build_suspension(centerline, elevs, width, color) -> MeshData   # specs §B numbers
build_arch(centerline, elevs, width, color, water_y=-1.2, towers=False) -> MeshData
# mats: metal (towers/cables tinted via attrs["tint"]=0? no—use dedicated mats
# "landmark_steel" and "stone"), deck asphalt on top.
```

## build.py orchestration (integration, not an agent)

Order: fetch → parse → field → solve → network → terrain → junction meshes → road sweeps
+ markings → buildings (base_z = field.sample at centroid; over-water ≥50% verts → base 0
+ pier skirt) → landmarks (replace plain deck for detected spans' extra structure) →
props → trees. Every category one merged object; collections as v0.1.

## Scene export contract (for export_game.py)

build.py stores `scene["cb_export"] = json.dumps({...})` with:
`{"city": str, "bounds": {...}, "origin": {"lat","lon"}, "roads": [{id, name, class,
drivable, width_m, lanes, oneway, bridge, tunnel, length_m, centerline [[x,y,z] Y-up
GAME coords: (x, z_up, −y_north) → glTF]}], "devices": [{id, kind, position, heading_rad}],
"buildings": [{id, name, tier, position}], "spawn": {...}}`.
export_game.py: operator reads it, writes unity_city.json (schema per
specs/export-landmarks-props.md §A, formatVersion 1) + exports CityBuilder collection to
city_scene.glb (bpy.ops.export_scene.gltf, use_selection off, collection filter) +
citymap_spawn.json. Spawn scoring per spec.
