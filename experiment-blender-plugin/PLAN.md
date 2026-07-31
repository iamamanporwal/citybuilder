# CityBuilder Blender Plugin — Full Technical Plan (v3)

**Product statement.** The Blender plugin *is* the CityBuilder product, rebuilt on a real
3D kernel. The web app proved the pipeline (OSM → game city) but hits browser ceilings:
no real booleans/bevels, canvas-only textures, no hand-editing, fragile large scenes.
The plugin must reach **full feature parity with the web app**, then exceed it where
Blender is stronger (photo PBR, real modelling ops, Cycles showcase renders, artist
touch-up), and feed the car game through the existing export contracts.

**North star for every decision:** the city must look *showcase-good* — first from the
driver camera (roads are the core product), second in aerial beauty shots.

Current state: **v0.5 shipped** (commit 30b2e2a) — framed roads, junction pads,
elevation solve + flat/hills/DEM terrain, buildings v2, landmark bridges, props,
29 procedural materials, unity_city.json + GLB export, headless test matrix, installed
in Blender 5.1.2. This plan defines everything from here to v1.0.

Reference docs: [SPEC.md](SPEC.md) (module contracts) · [specs/](specs/) (algorithms
extracted verbatim from the app source) · [README.md](README.md) (usage).

---

## 1. Feature parity matrix (web app → plugin)

Every subsystem the web app has, its plugin status, and where it lands. "App source"
names the file(s) whose semantics we port 1:1.

| # | Web-app subsystem | App source | Plugin v0.5 status | Target |
|---|---|---|---|---|
| 1 | Overpass ingest, water whitelist, multipolygons | `src/ingest/overpass.ts` | ✅ ported (split ways/relations fetch) | — |
| 2 | Coastline assembly (sea = complement of land) | `overpass.ts` coastline §, docs | ❌ missing (SF Bay renders as land) | v0.7 |
| 3 | Tiled fetch + 12 km² cap (large areas) | `overpassFetch.ts` | ❌ radius ≤ 1.5 km, single request | v0.8 |
| 4 | Framed roads (curb/lawn/footpath, a2) | `framedRoads.ts`, `roads.ts` | ✅ ported + crown/superelevation | — |
| 5 | Lane markings, crosswalks, stop lines | `roads.ts` | ✅ geometry strips | v0.6: wear pass |
| 6 | Polygonal junctions ("Lego rule") | `roads.ts` §5 | ✅ v0.8 junction kit (wedge ring + offset corner bands) | — |
| 7 | Parallel-way handling (dual carriageways, cycle tracks) | (app: coplanar overdraw) | ❌ overlapping surfaces | v0.6: merge pre-pass |
| 8 | Corridor elevation solve + §15 junction clustering | `procgen/corridor/` | ✅ ported (two-pass Gauss-Seidel) | — |
| 9 | Terrain field (fbm/riverbed/valley) + road conform | `procgen/terrain/` | ✅ ported + real DEM | — |
| 10 | Road-kit textures (asphalt/paver albedo+normals) | `materials/library.ts` | ⚠️ procedural nodes only | **v0.6: photo PBR (NOW)** |
| 11 | Building Recognizer (facade/roof/tint fusion) | `src/recognizer/` | ⚠️ tag-only kind heuristic | v0.7 |
| 12 | Roofs (shapes, cornices) | `buildings.ts` | ⚠️ gabled/hip approx | v0.7: bpypolyskel |
| 13 | Landmark catalog (wikidata → template) | `scene/landmarks.ts` | ✅ bridges only | v0.7: towers/domes |
| 14 | Placement engine (lamps/signs/benches, clearance) | `props.ts`, `signMath.ts` | ✅ lamps/signals/signs | v0.7: benches/bins/zones |
| 15 | Roadside vegetation (grass tufts, shrubs, verges) | `vegetation.ts` | ❌ missing | v0.6 |
| 16 | Trees (instanced, land-cover gated) | `props.ts` | ✅ basic instancing | v0.6: variety + forests fill |
| 17 | Over-water buildings → piers | `areas.ts`, `registry.ts` | ✅ ported | — |
| 18 | Plazas (raised paver slabs) | `roads.ts` PLAZA_CURB_H | ✅ prisms +0.14 | — |
| 19 | Road width scaling ("stretch roads" ×k) | `roadScale.ts` | ❌ missing | v0.8 |
| 20 | Traffic semantics (speed, signs, devices, audit) | `export/semantics.ts` | ⚠️ roads only, devices=[] | v0.8 |
| 21 | Collider GLB (formatVersion 2, extras contract) | `export/colliderGlb.ts` | ❌ missing | v0.8 |
| 21b | Baked glTF-safe materials + COLOR_0 + GLB audit | `export/bundle.ts` (bake is new) | ✅ v0.9.5 (`bakelib`/`vertexcolor`/`glbaudit`) | — |
| 21c | Mesh compression (Draco) | `export/optimize.ts` | ✅ v0.9.5 toggle — measured 87.1 → 12.0 MB | default-on: TBD |
| 22 | Minimap GLB, spawn v1, semantics v3 JSON | `export/bundle.ts` | ⚠️ spawn ✅, others missing | v0.8 |
| 23 | Asset library (Sketchfab/CC0 curated GLBs) | `asset-library/` | ❌ missing | v0.9: KayKit props |
| 24 | Screenshot-audit QA loop | `__cb` bridge + Playwright | ⚠️ render matrix exists | v0.6: pixel asserts |

---

## 2. Architecture (unchanged core, three additions)

The v0.5 architecture holds: **pure-Python generator modules emit `MeshData`** (python3-
testable, inline self-tests), only `build/matlib/textures/export_game/__init__` touch
`bpy`. All numeric semantics come from `specs/*.md`. Additions:

```
citybuilder_osm/
  texcache.py        NEW (pure): ambientCG download → disk cache → {key: PBR map paths}
  matlib.py          UPGRADE: photo-PBR node builders w/ procedural fallback per key
  vegetation.py      NEW (pure): verge tuft/shrub planner (app vegetation.ts port)
  roadmerge.py       NEW (pure): osm2streets pre-pass — parallel-way merge, short-link
                     collapse, then trim-back junction polygons
  recognizer.py      NEW (pure): building look fusion (tags → zone → hash fallback chain)
  colliders.py       NEW (bpy): collision GLB with extras contract v2
```

**Texture policy (the showcase requirement):** photographic CC0 PBR from ambientCG
(verified live 2026-07-23), fetched on first build into the extension user directory
(`bpy.utils.extension_path_user`), cached forever, loaded as image materials. If the
download fails or the user disables it → v0.5 procedural nodes (nothing breaks offline).
CC0 = redistributable in the game with zero obligations.

---

## 3. Subsystem deep-dives

### 3.1 Photo-PBR texture pipeline (v0.6 — building now)

- **Source**: `https://ambientcg.com/get?file={AssetID}_{Res}-JPG.zip`; 2K default
  (≈4–8 MB/asset), 1K on Low quality. Zip members: `*_Color.jpg`, `*_NormalGL.jpg`,
  `*_Roughness.jpg`, `*_AmbientOcclusion.jpg` (some), `*_Displacement.jpg` (unused).
- **Curated set** (API-verified asset IDs → material keys):
  | key | asset | physical size |
  |---|---|---|
  | asphalt / asphalt_old | `Asphalt031` (old = −18% value multiply) | 4.0 m |
  | sidewalk | `PavingStones151` (concrete slabs) | 2.4 m |
  | paver (plazas, cobble streets) | `PavingStones138` | 2.0 m |
  | curb + concrete + stone | `Concrete034` | 3.0 m |
  | building_wall (plaster) | `PaintedPlaster017` | 3.2 m (1 storey) |
  | building_wall_brick | `Bricks104` | 2.8 m |
  | roof_tile | `RoofingTiles013A` | 2.0 m |
  | grass / terrain base | `Grass004` | 3.0 m |
  | terrain rock (slope splat) | `Rock058` | 4.0 m |
  | gravel (rail ballast) | `Gravel023` | 2.0 m |
- **Node graph per textured key**: UV → Mapping(scale 1/size_m) → Color(sRGB)
  ×AO(0.75 mix)×tint-variation → Base Color; Roughness(Non-Color) → Roughness;
  NormalGL(Non-Color) → Normal Map(strength 1.0; 0.6 for facades). UVs are already
  metres everywhere (v0.5 invariant), so mapping scale = 1/physical-size — no per-mesh
  work. Water/markings/metal/glass/lamp stay procedural (they read better).
- **Facades**: photo plaster/brick base + the existing procedural window grid mixed ON
  TOP (windows cut into the photo wall, lit-window emission kept). Brick vs plaster
  chosen per building by `tint` attr threshold (~35% brick) until the recognizer lands.
- **Terrain**: grass photo base, rock photo mixed by the existing per-face `rock` attr
  + high-frequency noise breakup at the blend edge.
- **Wear layer (same milestone)**: multiply onto asphalt — wheel-path bands ±0.9 m from
  lane centres (+10% value), centre oil band (−18%), noise-masked; worn-white markings
  sRGB(150,148,140) rough 0.75 (EN-1436 anchored, never pure white).
- Attribution UI footer: "Textures: ambientCG (CC0)".

### 3.2 Road network v2 (v0.6) — the osm2streets port (Apache-2.0)

Replaces the convex-hull pads and fixes parallel ways. Exact steps (from
`geometry/general_case.rs` + docs, licence-verified):
1. **Pre-pass** (`roadmerge.py`): (a) collapse degree-2 nodes joining same-class ways;
   (b) two-pass short-link merge: run trim once, delete internal links < 15 m between
   junction clusters, re-solve merged node at averaged centre; (c) **parallel-way merge**:
   detect sidepaths/dual carriageways (parallel within 1.2×(w₁+w₂)/2 for > 60% of length,
   same bearing ±15°) → absorb cycleway/footway into the host road's cross-section as
   extra bands; dual carriageways keep two ways but clamp widths so edges meet at the
   median (no overlap, one shared median band).
2. **Thicken** each incident centerline ±width/2 (miter, bevel past 2× miter limit).
3. **Corners**: for each cyclically-adjacent road pair around the node, intersect right
   edge of k with left edge of k+1 on the halves nearest the node → wedge corner point.
4. **Trim**: per road, perpendicular line through each corner ∩ centerline; trim by the
   **max** distance (guarantees no overlap).
5. **Pad ring**: walk roads clockwise appending [right-end, corner, left-end]; dedupe
   < 0.1 m; ear-clip. Roads meet the pad at right angles → stop lines/crosswalks perfect.
6. Degenerates: 1 road → semicircular cap; 2 roads → connecting quad; roundabouts
   (`junction=roundabout`) → island + circulating band (kit numbers: island R6, ring +7).
7. Lane graph for markings/wear: lane i centre = offset of trimmed centerline at
   (i+0.5)·lane_width − half.

### 3.3 Roadside vegetation (v0.6) — port `vegetation.ts` verbatim

Zone rules (spacing m / shrub-every-N / band m): park 1.1/5/5.0 · residential 1.6/7/3.6
· none 1.4/6/4.5 · retail 2.8/0/2.4 · commercial 2.9/0/2.4 · industrial 2.2/9/3.0.
Offset = half + 1.4 + hash·band, both sides, land-cover gated (grass/bare only), reject
inside carriageway (margin 0.3), dry-tuft drop at hash > 0.55. Budgets: 26 000 grass,
6 000 shrubs. Blender realisation: 3 grass-clump template meshes (crossed quads,
alpha-tested card texture generated procedurally) + shrub icospheres, **instanced via
`collection_instance` or geometry-nodes scatter on a per-road curve** — one object per
road side, not 26 000 objects. Forest/park fill: poisson-ish hash scatter of tree
instances inside forest rings (1 per ~90 m², cap 3 000).

### 3.4 Buildings v3 (v0.7)

- **bpypolyskel vendored** (GPL-3, pin ≥ 2026-03-13 commit): true straight-skeleton
  hipped/complex roofs; `polygonize(verts, firstVertIndex, numVerts, holesInfo, height,
  tan, faces)`; wrap in try/except (spike-loop raise) → fall back to current approx.
- **Recognizer port** (`src/recognizer` chain): explicit tags → landuse zone → era/
  region heuristics → deterministic hash. Output per building: `{facade: plaster|brick|
  glass|panel, roof: tile|flat|metal, tint}`. Drives material slot + window style.
  Glass-tower path: curtain-wall material (photo glass + mullion grid) for h ≥ 40 m
  commercial.
- `building:part` assembly (min_height stacking — parser already keeps min_height).
- Cornices/parapets kept; add balconies (inset boxes on residential ≥ 4 storeys, hash-
  gated) and ground-floor storefront band (darker glass, 4.2 m) on commercial streets.

### 3.5 Landmarks & assets (v0.7 → v0.9)

- Keep parametric suspension/arch bridges. Add: church towers/spires (building kind
  church → pyramidal spire + cross), domes (`roof:shape=dome` → UV-sphere cap), water
  towers, chimneys (industrial). Catalog stays wikidata/name/structure keyed.
- v0.9: KayKit City Builder Bits (CC0, bundleable GLBs) replace parametric lamps/
  signals/benches where higher fidelity is wanted; `bpy.data.libraries.load` from a
  bundled `.blend` (research: never Python-generate node groups / heavy assets).

### 3.6 Water & coastline (v0.7)

Port the app's coastline assembly: `natural=coastline` ways stitched into runs; land is
LEFT of way direction; close each open run along the scene-rect boundary on its land
side; union → sea = rect minus land. Sea surface at −1.2 with the same shore/riverbed
compositing. Fixes SF Bay/oceanfront cities. Also: `water=river` relation holes
(islands) already work — add flow-aligned ripple anisotropy later (nice-to-have).

### 3.7 Export bridge completion (v0.8)

Match `bundle.ts` artifact-for-artifact: `city_collision.glb` (merged colliders,
`formatVersion:2`, node extras `{collider:{kind,halfExtents,…}, semantics:{class,
featureId,roadClass,drivable,bridge,sensor,static,merged}, physicsMaterial:{friction,
restitution,surfaceTag}}`, groupKey merge rule, 12-seg cylinders) · `city_surface.glb`
(drivable subset) · `citymap_minimap.glb` (flat y=0 class-colored ribbons, `mm_<hex>`
meshes) · `city_semantics.json` (semanticsVersion 3, traffic_audit, cross_section,
elevation blocks) · devices array filled from placed props (signals/signs with
heading_rad). Then Draco compression toggle and KTX2 bake (Cycles bake → basisu) last.

### 3.8 Scale & UX (v0.8)

- **Tiled Overpass fetch** (port `overpassFetch.ts`): ~1 km² tiles, dedupe by element
  id, per-tile mirror failover, 12 km² cap; relations fetched once at full bbox.
- **Modal build operator**: fetch on a worker thread, `wm.event_timer` pump, progress
  bar + cancel; UI never freezes.
- Disk cache of Overpass JSON per (bbox, contract-hash) → instant rebuilds, offline demos.
- Road width scaling ×k (port `roadScale.ts` displacement field) as a UI slider.
- Perf: keep one merged mesh per material family; target ≤ 60 s for r=800 m Med.

### 3.9 QA (continuous)

- Module self-tests (`python3 module.py`) — 12/12 green stays mandatory.
- Headless matrix: quick/prague/london/goldengate + **texture smoke** (all textured
  materials load, image count ≥ N) + **pixel asserts** on renders (mean-brightness bands
  per region: sky/road/facade — catches the "navy stripe" class of bug automatically).
- Golden Overpass fixtures (recorded JSON) for offline deterministic regression, same
  philosophy as the app's water invariants.

---

## 4. What is already built (v0.5 inventory — verified, shipped, installed)

Every item below is committed (`30b2e2a`), self-tested, and exercised by the headless
matrix on Blender 5.1.2. This is the foundation the roadmap builds on — none of it is
speculative.

**Modules (12 green, `python3 module.py` self-tests + Blender-side tests):**

| Module | What works today | How it was verified |
|---|---|---|
| `geom.py` | MeshData kit, hole-aware tessellation (ear-clip fallback), miter offsets, spatial grid, ring clipping (Sutherland–Hodgman), prisms w/ courtyard holes | unit self-tests (area-exact tessellation, clip areas) |
| `overpass.py` | Graph v2 ingest: water whitelist, building holes via multipolygons, roof/lanes/maxspeed/oneway/layer/structure tags, rails, prop nodes; split ways/relations fetch, 3-mirror failover | self-tests + live Prague/London fetches |
| `elevation.py` | Terrain field (flat/hills/**real DEM** via AWS terrarium + stdlib PNG decoder), two-pass Gauss-Seidel corridor solve, grade caps/class, §15 junction clustering, cosine bridge ramps, terrain-following path fallback | 5 self-tests + live DEM check (96.6 m relief at Golden Gate, centre-normalised, deterministic) |
| `roadnet.py` | Junction detection/clustering, arm trimming (arc-length interpolated cuts), densify, pass-through joint rule, SegDesc/JunctionDesc contracts | 5 self-tests (+, T, chain, stub, cluster) |
| `profile.py` | Framed sweep (curb .16 / lawn .04 / footpath .16 / foundation −.35), crown 2% + superelevation + 6 m fades, class markings (dash 3/9, double-yellow, edge lines), bridge decks + parapets + piers, along-metres UVs | self-tests (band z-levels exact, dash counts, curved no-NaN) |
| `junctions.py` | Pad hull + fillet, corner curb/footpath arc bands, zebra crosswalks, stop lines | self-tests (4-arm, T) |
| `terrain.py` | Conformed ground grid (roads burn in, 14 m cubic shoulders), rock-slope attr, `make_conform_sampler` reused by areas/props | self-tests + 62 k-quad perf check (0.7 s) |
| `roofs.py` | Walls w/ courtyards, gabled/hipped-approx/pyramidal/flat+parapet/cornice, facade UV metres, per-building tint attr | self-tests (ridge z exact, courtyard face counts) |
| `props_gen.py` | Lamp/signal/signs/bus stop/bench/tree/shrub templates; curbside push (half+0.7), lamp spacing/jitter/dedupe, carriageway clearance via grid | self-tests (counts, alternation, clearance) |
| `landmarks_gen.py` | Catalog (wikidata/name/structure) → suspension (towers 30/70 %, parabolic cables, hangers/16 m) + stone arch (spans, cutwaters, gate towers) | self-tests + Tower Bridge live over the Thames |
| `matlib.py` | 29 procedural materials incl. facade window-grid w/ ~18 % lit windows + tint attr, terrain splat, water ripple | headless render grid test |
| `export_game.py` | `unity_city.json` (formatVersion 1, X-negation, spawn scoring, default speeds), `citymap_spawn.json`, `city_scene.glb` | headless contract test |

**Integration (build.py/UI):** field → solve → network → terrain → junctions → sweeps →
areas (draped, subdivided) → buildings (over-water piers) → landmarks → instanced props
→ `cb_export` payload. UI presets, terrain modes, quality, seed. Cycles-on-Metal
showcase renderer. Test matrix: quick (10 s), Prague 500 m (≈2 min, 1137 buildings/312
junctions), London 600 m (Thames + 4 landmark spans).

**Hard-won fixes already banked** (don't re-learn these): relation rings must be clipped
to the scene rect; flat crown facets Fresnel-mirror the sky → smooth + sharp-from-angle
30°; legacy path profiles must ride the terrain field; giant park relations 504 → split
ways/relations fetch; Blender 5.x enum/manifest quirks.

### 4.1 Junction kit (v0.8) — what replaced the hull pads

The visible defect: at a 4-way crossing the four ribbons' **footpaths overlapped each
other** and rendered as a cross of pavement lying across the asphalt, with circular
corner arcs floating clear of the bands they were meant to continue.

Three things were wrong and all three are fixed:

1. **`roadnet.py` only trimmed for the carriageway.** Trim was `max(0.58·w·0.72,
   0.55·w)` — clear for the asphalt, but a framed street carries curb + lawn +
   footpath for another ~2.5 m per side, so the corners were already occupied when
   `junctions.py` got there. Trim is now the **frame wedge**: for each cyclically
   adjacent arm pair, intersect a's LEFT frame edge with b's RIGHT frame edge
   (`_frame_wedge`, exact for 90°, `None` for a through pair) and pull each arm back to
   its own intersection distance + 0.15 m. `profile.frame_half()` is the single source
   of the cross-section footprint, so the trim tracks the class presets automatically.
   Short blocks give the frame **surplus** back (never the Lego-rule base) so a tight
   grid doesn't lose whole segments — a 14 m block still renders a ribbon.
2. **Corner bands were arcs at one radius per junction.** They are now **parallel
   offsets of the pad ring itself** (`_corner_band`), with the band widths lerped along
   each span from arm a's preset to arm b's. Because the pad's mouth corners sit at
   `width/2 + REVEAL_W`, the junction's curb face is exactly the ribbon's curb face and
   the footpath meets it edge-for-edge. Wedge corners get a curb-radius fillet
   (`0.42·min(width)`, 1.2–6 m); mouth corners stay sharp so the ribbon butts flush.
   The pad ring for a 4-way is therefore a **plus** with rounded inner corners, not a
   blob out at the mouths.
3. **Pad was flat at the node height** and **markings sat on the ribbon.** The pad is
   now a least-squares **plane through the arm mouth elevations** (`pad_plane`,
   gradient clamped to 12 %), so on a graded street it still meets every ribbon end.
   Crosswalks and stop bars moved **inside** the pad (negative station), sized to the
   arm's throat depth measured on the raw wedges — one flat plane, no float, no fight.

Also: `profile.sweep_road` no longer end-caps frame bands at a junction end (the
junction continues them) — that removed a 0.5 m concrete slab from the mouth of every
sidewalk in the city.

### 4.2 Surface hygiene (v0.8) — what killed the flicker

"Textures flickering" was z-fighting, and "grass on the road" was the same defect seen
from above. Measured on a Prague 300 m build with a ray-cast audit (48 400 samples on a
2 m grid, counting stacked surfaces closer than 3 cm):

| | before | after |
|---|---|---|
| coplanar surface pairs | 3 689 (7.62 %) | 164 (0.34 %) |
| greenery/terrain drawn over road surface | 213 | 1 |

Causes, in order of how many samples each accounted for:

- **The conformed terrain was exactly the road elevation** (2 544 samples). The crown is
  0 at the kerbs, so ground and asphalt edge were literally the same plane.
  `terrain.make_conform_sampler(..., sink=)` now drops the conformed height
  `ROAD_SINK = 0.18 m` below the carriageway, faded out by the same shoulder weight. The
  road's own skirt runs to −0.35, so the sink never shows. Junction pads got their own
  corridor discs — the pad is wider than any of its arms' corridors, so the terrain grid
  used to poke up between the mouths.
- **Area polygons draped over roads** (OSM parks/greens run to the centreline).
  `build.pavement_mask()` returns the finished-road footprint (frame + junction pads,
  bridges excluded) and `_subdivided_area` **cuts it out** with crack-free red-green
  refinement — an edge splits when it's too long for the terrain OR straddles the kerb
  line, neighbours share midpoints through one cache, then triangles are dropped by
  centroid. The cut follows the kerb to ~1.5 m; it is invisible because the terrain
  underneath is grass-textured too.
- **Verge tufts planted on the sidewalk** — base on the terrain, blades through the
  slabs. `vegetation.plan_roadside(blocked=, inset_of=)` rejects against the same mask
  and starts the band at the frame edge, so density survives.
- **Plazas were an absolute 0.0 → 0.14 prism** (floated or buried on any relief). They
  now sit on the highest ground they cover (capped 0.8 m above the mean), sampled from a
  **no-sink** conformer so the slab stays above the streets it swallows — and a footway
  whose whole centreline is inside a plaza is **absorbed** (`PLAZA_ABSORBS`): the square
  is that path's surface, drawing both stacked a raised slab on a ribbon.
- **Depth precision.** Blender's 0.1 m default near plane leaves ~15 cm of depth
  resolution at 500 m in a 2 km scene, so even correct 5 cm offsets shimmer.
  `build.setup_view_clipping()` sets every viewport and camera to near 0.4 / far
  `max(2000, radius·6)` — ~4× the precision, free.
- Per-kind area lifts were bumped and given a per-polygon nudge (`AREA_LIFT_STEP`) so two
  overlapping polygons of the *same* kind aren't coplanar either.

Reusable hooks this left behind, for the realism work in §9: `profile.frame_half()`
(authoritative road footprint), `build.pavement_mask()` (is this point paved?),
`build.plaza_index()`, `junctions.pad_plane()` / `pad_layout()` (pad ring + corner spans
+ raw wedges — decals, curb ramps and turn arrows all want these).

### 4.3 Photoreal pass (v0.9) — Tier 0 + most of Tier 1

Shipped from §7. New modules: **`decals.py`** (pure) and **`lighting.py`** (bpy).

**Lane graph (closes the Phase 1 `[~]`).** `profile.lane_count()` /
`lane_boundaries()`. Before this a 4-lane arterial was painted exactly like a
2-lane street — one centre line and nothing else — which is why wide roads read
as runways. Now: a dashed separator on every interior lane boundary, edge lines
on motorway/trunk/primary/secondary, no centre line on oneways (they divide the
whole width instead of each half). The OSM `lanes` tag is clamped by the room
actually available (`width // 2.6`), because `lanes=6` on a 5 m residential
street is common and used to be believed.

**Surface realism.**
- `matlib.set_look(wetness, macro, wear)` — three global dials, wired to UI
  sliders. They change the node GRAPH, so cached materials carry a `cb_look`
  stamp and rebuild when a dial moves (otherwise dragging Wetness and
  rebuilding silently rendered a dry city).
- **Macro variation**: an ≈80 m brightness field multiplied onto every ground
  surface. One 2 K tile repeated across a city is the loudest CG tell at the
  grazing angles a driver camera uses; this breaks the repeat at a scale no
  texture contains.
- **Wetness**: puddle mask (low-frequency noise, floods further as the dial
  rises) → roughness 0.055 and a 0.55 albedo multiply, plus damp sheen
  everywhere. The single biggest cheap win on asphalt.
- **Paint**: EN-1436 in-service grey-white `#96948c`, not `#ffffff`, with a
  noise erosion mask blending it back toward the asphalt underneath.
- **Roughness floors on every ground material.** A grass roughness map dips
  below 0.5, and a near-horizontal band seen from 1.6 m is all grazing angle:
  the tree-lawn Fresnel-mirrored the sky and rendered as a **white stripe down
  every street**. Same class of bug as the flat-crown navy stripes. matlib's
  self-test now fails if any ground key ships without `rough_min`.

**`decals.py`** — manholes, gutter gullies, trench reinstatements, tarred crack
seams and braking rubber, hash-scattered per segment and clear of junction
mouths. Each rides the carriageway through the same crown/superelevation
formula `profile._surf_z` uses; the self-test cross-checks the two agree on a
banked curve, which caught a mirrored positive-left/positive-right convention
that looked perfect on every straight road.

**`lighting.py`** — Nishita sky + a matched sun lamp (shadows agree with the
backdrop), height-falloff atmosphere, AgX + contrast look + exposure, and the
EEVEE knobs worth having. Four presets (golden / noon / overcast / night).
Notes worth keeping:
- Blender 5.2 renamed the physical sky enum (`NISHITA` →
  `MULTIPLE_SCATTERING`) and `dust_density` → `aerosol_density`; every sky knob
  is probed, never hard-coded.
- `haze` is an **optical depth across one scene radius**, not a density. A
  fixed density tuned on a 250 m fixture white-outs an 800 m city.
- AgX look identifiers are prefixed (`AgX - Punchy`) and the RNA enum reports
  nothing useful in background mode, so candidates are tried in order and the
  self-test fails if the look ends up `None` (which renders flat).

**Edge bevel** — a clamped 3 mm angle-limited Bevel modifier on roads,
junctions, areas and buildings. Razor-sharp 90° arrises are the #1 close-range
CG tell; it is non-destructive so an artist can dial or drop it.

**`test_offline_scene.py`** — full build from synthetic OSM elements, no
network. Overpass 502s regularly and used to block all visual verification; this
also asserts the lane graph, decals, lighting rig and bevel, and renders four
fixed cameras as a stable A/B target. The fixture splits its ways at every
crossing, because roadnet detects junctions from shared way ENDPOINTS and a
naive grid of full-length ways produces zero junctions.

## 5. In pipeline — partially built or known-broken (with the exact workaround needed)

Ordered by showcase impact:

1. **Textures (IN PROGRESS — Phase 0).** `texcache.py` written + self-tested; ambientCG
   IDs verified live. Remaining: matlib photo builders (§3.1 node graph), facade photo
   base under the window grid, terrain splat photo pair, asphalt wear layer, UI toggle,
   texture smoke test. *Everything else about materials already works — UVs are metres
   everywhere, so this is purely a matlib upgrade.*
2. **Parallel-way overlap** (dual carriageways, Cable-St cycle tracks): surfaces
   overlap at slightly different z. Workaround shipped (paths follow terrain), real fix
   is the `roadmerge.py` pre-pass (§3.2 step 1) — detection is straightforward
   (bearing ±15°, gap < 1.2×Σhalf, >60 % length overlap); absorb-or-clamp then feeds the
   existing sweep unchanged. *Still open for arms meeting at a junction: two parallel
   arms 6 m apart have no corner for the frame wedge to trim against (roadnet test 5).*
3. ~~**Junction pads are hulls**~~ — **FIXED in v0.8**, see §4.1.
4. ~~**Roads flicker / grass draws on the carriageway**~~ — **FIXED in v0.8**, see §4.2.
4. **Golden Gate scenario blocked by Overpass mirror load** (ways query itself 504s
   at peak). DEM + landmark code paths are individually verified; needs the tiled fetch
   (Phase 5) or an off-peak CI run. Not a code defect.
5. **Hipped roofs are ridge approximations**; complex/concave → flat. bpypolyskel
   vendoring (Phase 3) supersedes; keep approx as the exception fallback.
6. **Facade window scale** reads oversized on low/long buildings (grid derives from
   UV metres — correct — but storefronts/attics aren't differentiated). Recognizer +
   storefront band (Phase 3) fixes the read.
7. **`devices: []` in unity_city.json** — placements exist in build.py but aren't
   serialised with headings yet (Phase 5, ~50 lines: thread placements into
   `_export_payload`).
7b. ~~**The exported GLB is untextured white in every engine**~~ — **FIXED in
   v0.9.5.** Root cause: Blender's glTF writer only translates an image or a
   constant on a Principled socket; every matlib graph is procedural, so the
   writer silently dropped the Base Color link and wrote its default (white).
   Measured 37/67 materials white; the other 30 shipped raw ambientCG albedo
   with the AO/tint/wear/macro/wetness layers discarded. Fix: `bakelib.py`
   bakes each material to metre-true tiles and rebuilds it glTF-native,
   `vertexcolor.py` carries per-face variation as COLOR_0, `glbaudit.py` gates
   the export, `test_bake.py` pins it. See §7c for what is still open.
7bb. ~~**Baked textures read blurry on grass, terrain, asphalt and facades**~~
   — **FIXED in v0.9.6.** v0.9.5 baked at a fixed 512 px, so texel density was
   a function of tile size: grass resolved 85 px/m and terrain 43 px/m against
   512 px/m on a 1 m manhole, and the soft surfaces are exactly the ones a
   driver camera spends its pixels on. Fix: `resolution_for()` derives
   resolution from a px/m target (Low 128 / Med 256 / High 384), several
   oversized tiles were halved to stay inside the budget, and `test_bake.py`
   asserts a 120 px/m floor. Cost measured on Prague at Medium: +1 MB of
   texture for 4-8x the density. Card art went 128 -> 256 px at source.
7c. **COLOR_0 only reaches material slot 0 of a multi-material mesh** (Blender
   5.2 glTF writer; the data on the Blender mesh is correct, verified against
   the evaluated depsgraph mesh). Asphalt wear on `Roads` and every
   single-material mesh survive; facade palette variety on `building_wall` does
   not. The export counts and reports the dropped slots. Two candidate fixes,
   neither started: (a) duplicate + `mesh.separate(type='MATERIAL')` the merged
   objects for the export only, (b) bake one material variant per palette entry
   and remap `material_index` by tint bucket. (b) is exporter-independent and
   costs ~12 extra materials; (a) is general but touches object identity.
7d. **Resident texture VRAM is over budget at Medium and High** — the export's
   dominant runtime cost, and the file size hides it completely because PNG/JPEG
   decompress to full RGBA on the GPU. Measured over the 46-material tile
   library at 3 maps each, with full mip chains:

   | Texture detail | v0.9.6 | v0.9.7 (role ceilings) | v0.9.7 + KTX2 |
   |---|---:|---:|---:|
   | Low 128 px/m | 203 MB | 203 MB | **51 MB** |
   | Medium 256 px/m | 813 MB | **460 MB** | **115 MB** |
   | High 384 px/m | 1665 MB | 570 MB | **143 MB** |

   Budget is 192 MB desktop / 96 MB mobile. A Medium export used to reside as
   **~813 MB** behind a ~60 MB file — a browser thrashing at 20 FPS with nothing
   in the log to explain it. **Partly fixed in v0.9.7:** `bakelib.ROLE_CEILINGS`
   caps resolution per role on top of the density target (the 6.4 m facade tile
   no longer reaches 2048 px), `textures_manifest.json` and the export operator
   report resident VRAM, and `glbaudit` rule B4 fails the export over budget.
   **Ceilings alone are not enough** — 1.8×, and Medium is still 2.4× over.
   The remaining fix is KTX2/Basis (`tools/ktx2-encode.mjs`, written and
   dry-runnable), which stays compressed on the GPU and brings Medium to 115 MB.
   It needs the native `toktx` binary, which is not yet part of the toolchain, so
   **until then export at Low for browser targets.** Codec policy is already
   encoded: UASTC for normal/ORM (ETC1S ringing reads as roughness banding) and
   UASTC for every `alphaMode: MASK` material (ETC1S's coarse alpha slice
   dissolves a grass-blade mask, making foliage worse than uncompressed).
7e. ~~**Night windows are wrong in every export**~~ — **FIXED in v0.9.8.** Two
   bugs that cancelled each other out, so neither showed up on its own: the
   emissive bake read the Emission COLOUR socket and discarded the node-driven
   STRENGTH that masks the lit cells (every texel emitted → whole buildings
   glowing as one slab), and the gate itself was a white-noise hash at 0.82.
   A hash cannot survive the bake: `bakelib._FACADE_TILE` is 2 columns x 2
   floors, so the whole exported city samples only FOUR hash values — the same
   four constants for every facade material in every city — and none clears
   0.82. So fixing the mask turned *every* window lit into *zero* windows lit.
   Fix: bake normalised radiance (colour x strength) with the peak handed to
   `KHR_materials_emissive_strength` (`bakelib.emissive_plan`), and
   `matlib._lit_cell` lights one deterministic cell per 2x2 block (25%) on the
   period the baked base colour already repeats on. Cycles renders lose the
   per-cell scatter — the price of one tile per material. `test_bake.py` asserts
   every emitting material has an `emissiveTexture` AND that the map reads as a
   mask rather than a lit rectangle.

8. **Tree-lawn doesn't taper at junction mouths** (needs per-station variable offsets —
   `offsetPolylineVar` port, Phase 1).
9. **No benches/bins/vegetation/forest fill; single tree species** (Phase 2, pure ports
   of `vegetation.ts`/zone tables — specs already extracted).
10. **UI blocks during fetch; 1.5 km cap; no fetch cache** (Phase 5).
11. **Coastline seas missing** (SF Bay = land); algorithm spec'd in §3.6 (Phase 4).
12. **Collider/minimap/semantics exports missing** (Phase 5; contracts fully spec'd in
    specs/export-landmarks-props.md — mechanical port).

## 6. Execution roadmap — phases to v1.0

Each phase = one shippable version: matrix green + showcase renders + repackage/
reinstall + commit/push. Dependencies are listed so phases can't silently reorder.

### Phase 0 — "Showcase textures" → v0.6a  *(started; ~1 session)*
- [x] Verify ambientCG API + pin curated asset IDs (done, live-checked)
- [x] `texcache.py` download/cache module + offline self-tests (done)
- [x] `matlib.py`: `set_textures(maps)` + photo-PBR builder (Color×AO → Base, Rough,
      NormalGL → Normal Map; Mapping = 1/size_m); textured variants cached as `CB <key> T`
- [x] Composite builders: facade = photo plaster/brick base + existing window grid on
      top (brick vs plaster by tint threshold); terrain = photo grass/rock by `rock` attr
- [x] Asphalt wear layer (oil band + wheel paths from |lateral-UV|, noise-masked)
- [x] `__init__.py` toggle "Photo textures (ambientCG CC0)" default ON; build.py fetches
      to `extension_path_user` (source-run fallback ~/.cache) with progress; attribution label
- [x] Matrix + texture smoke (10 textured materials, 34 images) + offline-fallback proof
      (CB_NO_TEXTURES=1 run builds procedurally)
- Exit: driver-cam render with photographic asphalt/sidewalk/facades; offline build
  still works (procedural fallback proven by a no-network test run).

### Phase 1 — "Roads v2" → v0.6  *(the core-product phase; ~2 sessions)*
Depends on: nothing (parallel-safe with Phase 0, but ship after it).
- [x] `roadmerge.py` pre-pass: parallel-way detection (absorb cycle tracks as
      cross-section bands, footways silently; clamp dual-carriageway widths to a
      0.6 m median) — pure module, 5 self-tests (degree-2 collapse/short-link merge
      already covered by the elevation §B clustering)
- [x] osm2streets junction polygons in `junctions.py`: wedge-corner ring walk
      (left-edge × right-edge intersections, through-pair straight edges, shallow-
      wedge midpoint fallback) + curb-radius fillet; roundabout special DEFERRED
- [x] `profile.py`: `offset_polyline_var` port → tree-lawn tapers to 0 within 4 m of
      junction mouths; median side renders curb-only; absorbed cycle band at
      footpath level
- [x] Markings consistent via merged widths (post-clamp lanes); **lane graph
      landed in v0.9** (`profile.lane_count` / `lane_boundaries`): interior lane
      separators on every multi-lane carriageway, edge lines on
      EDGE_LINE_CLASSES, no centre line on oneways, and the OSM `lanes` tag
      clamped by the room actually available. Per-lane *wear* is still deferred.
- Exit: Cable Street renders as ONE cross-section (road + median + cycle track + walk);
  skewed junctions read clean; before/after renders in `renders/`.

### Phase 2 — "Living streets" → v0.6b *(shipped; foliage reworked in v0.9)*
Depends on: Phase 0 (grass card textures), Phase 1 (verge geometry stable).
- [x] `vegetation.py`: verge tuft/shrub planner (zone table §3.3, budgets 26 k/6 k),
      ONE merged object per kind per scene (not per side — cheaper still)
- [x] Grass card material (procedurally generated alpha texture, no downloads)
- [x] Forest/park interior fill (hash scatter, 1/90 m², cap 3 k) + 3 tree species
      templates (existing + columnar + broad) picked by hash
- [x] **v0.9 foliage rework.** Everything above shipped as smooth ellipsoids of
      flat `leaves` green, and at street level 6 000 of them read as green rocks
      — the planner was right and the *look* was the problem. Crowns and shrubs
      are now clusters of alpha **leaf cards** (`matlib.leaf_card`, a
      procedurally painted 128² leaf-cluster texture in the same spirit as the
      grass card) crossed on a golden-angle spiral over the placement
      ellipsoid, with a small solid core so they stay opaque edge-on and at
      distance. A verge shrub went from 32 tris to 3 quads + a 32-tri core, so
      this is prettier *and* cheaper. `props_gen._canopy` is the shared helper;
      `z_min` keeps low foliage out of the ground.
- [x] **Verge placement fixed in v0.8** — tufts used to be planted on the
      footpath with their base on the terrain 0.16 m below, so blades grew
      through the slabs (§4.2).
- Exit: residential street render shows populated verges; park/forest areas no longer
  empty green polygons; foliage reads as foliage from 1.6 m.

### Phase 3 — "Buildings v3" → v0.7  *(~2 sessions)*
Depends on: Phase 0 (photo facades).
- [ ] Vendor `bpypolyskel` (GPL-3, pinned ≥ 2026-03-13; keep headers) → true hipped/
      complex roofs behind try/except with current approx as fallback
- [ ] `recognizer.py`: fusion chain (explicit tags → landuse zone → era/region → hash)
      emitting {facade, roof, tint}; drives brick/plaster/glass/panel + roof material
- [ ] Curtain-wall material + mullion grid for h ≥ 40 m commercial; storefront band
      (4.2 m dark glass) on commercial ground floors; hash-gated balconies
- [ ] `building:part` stacking (min_height already parsed)
- [ ] Church spires/domes/water towers/chimneys in `landmarks_gen.py`
- Exit: Prague old town vs Manhattan midtown renders read visibly different; named
  churches get spires.

### Phase 4 — "Water everywhere" → v0.7b  *(~1 session)*
- [ ] Coastline assembly (§3.6: stitch runs, close along rect on land side, union,
      sea = complement) in `overpass.py` + fixture test (recorded SF coastline JSON)
- [ ] Beach/sand banding at sea shores; keep riverbed compositing
- Exit: Golden Gate scenario (off-peak) or recorded-fixture build shows the bay as water
  with the suspension bridge over it.

### Phase 5 — "Game bridge complete + scale" → v0.8  *(~2 sessions)*
- [ ] `colliders.py`: collision GLB (extras contract v2: collider/semantics/
      physicsMaterial, groupKey merge, 12-seg cylinders) + `city_surface.glb` subset
- [ ] `citymap_minimap.glb` (flat class-colored ribbons, `mm_<hex>`) +
      `city_semantics.json` v3 (cross_section, elevation, traffic_audit) + devices
      array from placed props (id/kind/position/heading_rad)
- [ ] Tiled Overpass fetch (~1 km² tiles, id-dedupe, relations once) + disk cache keyed
      (bbox, contract) + golden fixtures for offline CI
- [ ] Modal build operator (worker thread + timer pump + cancel); radius cap → 3.5 km
- [ ] Road width scaling ×k slider (port `roadScale.ts` displacement field)
- Exit: the car game loads a plugin export with zero loader changes (diff unity_city.json
  field-by-field against an app export of the same bbox); 12 km² build completes.

### Phase 6 — "Assets & publish" → v0.9 → v1.0  *(~2 sessions)*
- [ ] Bundle KayKit City Builder Bits (CC0) lamps/signals/hydrants/benches via packed
      `.blend` + `bpy.data.libraries.load`; keep parametric as fallback
- [ ] Draco toggle; KTX2 bake path (Cycles bake → basisu) for the game
- [ ] Extension-platform submission pass (manifest lint, docs, screenshots), artist
      how-to docs, style presets (EU old town / US downtown / JP dense), demo video
      script
- Exit: publishable listing; v1.0 showcase package.

### Phase 1b — "Junction kit + surface hygiene" → v0.8  *(shipped)*
- [x] Frame-aware junction trims in `roadnet.py` (`_frame_wedge`, surplus give-back)
- [x] `junctions.py` rewritten: pad-ring offset corner bands, per-corner curb fillets,
      least-squares pad plane, markings moved inside the pad
- [x] `profile.frame_half()` / `frame_widths()` as the one road-footprint authority;
      frame bands no longer end-capped at junction mouths
- [x] `terrain` road sink, junction corridor discs, `build.pavement_mask()`, red-green
      area clipping, plaza absorption, viewport clip planes
- [x] 14/14 pure-module self-tests green; matrix `quick` green; ray-cast audit
      7.62 % → 0.34 % coplanar, 213 → 1 greenery-over-road (§4.2)

### Phase 7 — "Photoreal pass" → v0.9  *(Tier 0 + most of Tier 1 shipped, §4.3)*
- [x] Tier 0: `lighting.py` (Nishita sky + matched sun, atmosphere, AgX + look),
      edge bevel, macro variation. Outstanding: sun-from-date/time, vignette.
- [x] Tier 1.1 wetness · 1.2 decals (bar arrows/text) · 1.3 paint wear ·
      1.5 lane graph (this also closes the Phase 1 `[~]`)
- [x] Phase 2 foliage rework — alpha leaf cards replace the `leaves` ellipsoids
- [x] `test_offline_scene.py` — network-free end-to-end + fixed A/B cameras
- [ ] Tier 1.4 curb ramps · 1.6 parking/bus bays · road arrows + painted text
- [ ] Tier 2 population (parked cars, roof clutter, facade depth, wires)
- [ ] Tier 3 render presets, LOD budget, audit gate wired into the matrix

**Photoreal does not fix the flicker.** `test_flicker.py` measures 555 ppm mean
on the offline fixture against its own **< 100 ppm** gate. The v0.9 work removed
the one new contributor it introduced (leaf cards interpenetrating their opacity
core, 377 → 0 — see `props_gen.CORE_CLEAR`), but the remaining pairs
(atmosphere↔surface, asphalt↔curb, curb↔grass, facade↔facade) are the stacked
architecture Phase 8 replaces. Do not spend more effort on the symptom here.

### Phase 8 — "Roads v3: junction kit + surface authority" → v0.10  *(planned; 4–5 sessions)*
**Full plan: [specs/roads-v3-junctions-and-surfaces.md](specs/roads-v3-junctions-and-surfaces.md).**
§4.1/§4.2 below fixed the *symptoms* of the two defects that still dominate the driver
view; measurement on a Prague 400 m tile (2026-07-27) shows the causes are structural:

- **Junctions:** `roadnet` detects junctions from way ENDPOINTS only, and OSM does not
  split ways at intersections — **854 intersections in one 400 m tile live at way-interior
  nodes** and get no pad and no trim. 77 % of the swept "roads" are pedestrian ways: 119
  `footway=crossing` ways are drawn as ribbons *across* the carriageway (the "cross"), 299
  `footway=sidewalk` ways as a second sidewalk *on* the framed one. Pad material is
  hardcoded `asphalt_old` → a dark blob in every cobbled street. Corner bands (offsets of
  a filleted ring) kink and pinch. Kerb returns are half a real radius.
- **Flicker:** the surface architecture *stacks* meshes a few cm apart everywhere (paint
  +5.5 cm, decals +2.2 cm, pad +1.5 cm, areas +5…11 cm, plazas +14 cm, terrain −18 cm).
  The §4.2 audit reported 0.34 % because it skips intra-object pairs — with that skip
  removed there are **149 intra-object coplanar samples, 797 greenery-over-road samples
  and 22 % of ribbon length overlapping another ribbon**.

Fix order: (A) instrumentation incl. a material-flip flicker detector, (B) topology —
`waysplit.py`, pedestrian-way classification, junction clustering, (C) `junction_kit.py`
— families (stub/link/tee/wye/cross/multi/roundabout), tangent kerb returns, welded
crowned mouths, junction-owned markings, curb ramps, islands, (D) `surface.py` one-owner
raster + land cover as a terrain mask + paint as coplanar inset faces, (E) renderer
hygiene, (F) validation. Gates in that spec §5 supersede the "must not regress" rule
below.

**Standing rules for every phase:** module self-tests stay green (15/15+ — `decals.py`
joined in v0.9); matrix runs before commit, and `test_offline_scene.py` when Overpass is
down; new algorithms come with numbers in SPEC.md first, code second; every
visual defect found in renders becomes a named fix in §5 before it's patched; the
ray-cast surface audit (§4.2) must not regress.

## 7. Photoreal / "AAA game map" track

The north star says *showcase-good from the driver camera*. Geometry parity with the web
app gets us a correct city; it does not get us a believable one. What separates a
procedural city from a shipped game map, roughly in order of payoff per hour:

**Tier 0 — the "it's a render, not a model" tells.** Cheap, enormous. **DONE in
v0.9** (§4.3) except where noted.

| # | Item | Where | Status |
|---|---|---|---|
| 0.1 | **Lighting rig operator** | `lighting.py` | ✅ Nishita sky + matched sun, 4 presets. Sun-from-date/time still TODO (presets set elevation/azimuth directly). |
| 0.2 | **Aerial perspective** | `lighting.py` | ✅ height-falloff volume, haze as optical-depth-per-radius |
| 0.3 | **Edge bevel everywhere** | `build.add_edge_bevel` | ✅ 3 mm clamped angle-limited modifier |
| 0.4 | **View transform + grade** | `lighting.py` | ✅ AgX + contrast look + exposure. Vignette still TODO (needs a compositor pass). |
| 0.5 | **Macro variation** | `matlib._macro_variation` | ✅ ≈80 m field on every ground material |

**Tier 1 — road surface realism** (the core product is the road).

| # | Item | Where | Status |
|---|---|---|---|
| 1.1 | **Wet/puddle layer** | `matlib._wetness` | ✅ v0.9, `wetness` slider (default 0 = dry) |
| 1.2 | **Decal system** | `decals.py` | ✅ manholes, gullies, patches, seams, scuffs. **Still TODO: turn arrows and painted text** — these need the lane graph (now available) plus alpha glyph textures, and `junctions.pad_layout()` gives the per-arm throat to place them in. |
| 1.3 | **Marking wear** | `matlib._marking` | ✅ EN-1436 colour + noise erosion. Per-wheel-path erosion (using `_asphalt_wear`'s bands) still TODO. |
| 1.4 | **Curb ramps + tactile paving** | `junctions.py` | ❌ TODO. Each corner span knows where its crosswalk is; ramp the kerb to 0.02 over 1.2 m and drop a tactile pad. Very visible at driver height. |
| 1.5 | **Lane graph** | `profile.lane_boundaries` | ✅ v0.9 — unlocks 1.2's arrows, bus/cycle tints, per-lane stop lines |
| 1.6 | **Parking + bus bays** | `roadmerge.py` | ❌ TODO. OSM `parking:lane:*` / `highway=bus_stop` → widen the cross-section locally. Street parking is a huge "real place" signal even before cars exist. |

**Tier 2 — scene population.** An empty city reads as unfinished no matter how good the
materials are.

| # | Item | Where |
|---|---|---|
| 2.1 | **Parked cars** along kerbs, hash-placed, 5–8 CC0 models, per-instance colour jitter | `props_gen.py` + Phase 6 asset bundle |
| 2.2 | ✅ **v0.9** — alpha leaf-card crowns with subsurface replaced the icosphere blobs (§4.3); sourcing real scanned tree models is a later upgrade | `props_gen._canopy` |
| 2.3 | **Roof clutter**: AC units, vents, aerials, water tanks, stair houses — hash-scattered on flat roofs | `roofs.py` |
| 2.4 | **Facade depth**: window reveals (inset 0.12 m), sills, balconies, ground-floor storefront signage planes | `roofs.py` |
| 2.5 | **Overhead**: traffic-signal mast arms over the pad, tram catenary, street-light arms | `props_gen.py`, `junctions.py` |
| 2.6 | **Bollards, bins, benches, hydrants, cycle stands, planters** at proper clearances | `props_gen.py` |
| 2.7 | **Grime**: AO-driven dirt gradient at every wall base and kerb, streaks under window sills | `matlib.py` |

**Tier 3 — pipeline.**

- **Two render presets**: EEVEE Next game-preview (fast, SSGI + shadows on) and Cycles
  showcase (adaptive sampling, denoise, 35 mm f/2.8 DOF for hero shots).
- **LOD + budget guard** so a 1.5 km scene with all of the above stays interactive:
  decimate distant buildings, cull props beyond N m, and merge **per (spatial cell,
  material family)**.
  > **Corrected in v0.9.7 — do not hold the old line.** This bullet used to read
  > "keep one merged mesh per material family (already the rule — hold the line)".
  > That rule is right for a still render and actively harmful for a driving game: a
  > mesh whose bounding sphere spans the whole city is never frustum-culled, so 100 %
  > of the geometry is submitted every frame no matter where the car is looking, and
  > every increase in map size is a linear FPS regression. Merge inside a **256 m
  > cell** instead — measured as the smallest cell that fits a 400-draw-call budget on
  > a 2.9 km map, where 512 m halves draw calls again but submits 9× the triangles the
  > camera cannot see. `glbaudit`'s B1 rule measures visible draw calls, not the file
  > total, precisely so that partitioning is rewarded rather than punished. Full
  > derivation and the cell-size sweep:
  > [docs/dart-racer-optimization-plan.md](../docs/dart-racer-optimization-plan.md) §W2.
- **Extend the ray-cast audit** (§4.2) into the headless matrix as a hard gate: fail the
  build if coplanar samples exceed ~0.5 % or greenery-over-road exceeds 5 samples. It
  caught every defect in this pass and it is cheap.
- **Pixel asserts** on renders (mean brightness per region: sky / road / facade) as
  already planned in §3.9.

Suggested order: **0.1–0.5 first** (one session, biggest visual delta), then **1.1 + 1.2**
(the road is the product), then Tier 2 alongside the Phase 6 asset bundle.

## 8. Risks & mitigations

- **ambientCG single-maintainer service** → aggressive disk caching; assets also mirror-
  able into the repo (CC0 allows committing them) if the API ever dies.
- **osm2streets port complexity** → land it behind a toggle; convex-hull path stays as
  fallback; port incrementally (pre-pass first — it alone fixes the worst artifact).
- **Overpass instability** (seen live: 502/504 storms) → tiling + disk cache + fixtures.
- **GPL-3 obligations** — plugin is GPL-3 already; vendored bpypolyskel/blosm-derived
  code keeps headers; game assets (GLB/JSON outputs) are NOT GPL (generated data).
- **Blender API churn** — extension pinned ≥ 4.2; matrix runs on the installed 5.1.2.

## 9. Attribution (ship in UI + game credits)

© OpenStreetMap contributors (ODbL) · Terrain: Mapzen/Tilezen via AWS Open Data,
SRTM/3DEP courtesy USGS · Textures: ambientCG (CC0) · Props (v0.9): KayKit (CC0).
