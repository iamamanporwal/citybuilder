# Roads v3 — Junction Kit v2 + Surface Authority

**Scope:** the two defects that decide whether the map reads as a real place from the
driver camera: (1) junctions, (2) flicker / surfaces drawn on top of each other.
**Status:** Phase A (instrumentation) and Phase B (topology) landed — see the phase
checklists in §4 for what is done and the measured before/after. Phases C–F pending.
**Baseline measured:** 2026-07-27, Prague Staré Město, lat 50.0870 lon 14.4208, radius
400 m, terrain FLAT, quality LOW, framed roads on — the exact settings in the reported
screenshot. Blender 5.2.0 LTS, EEVEE.

---

## 0. TL;DR — the two root diagnoses

**Junctions are bad because the road graph is wrong before junctions.py ever runs.**
`roadnet.build_network()` only sees way **endpoints** ([roadnet.py:133](../citybuilder_osm/roadnet.py#L133)),
and OSM does not split ways at intersections. In this 400 m tile **594 real
intersections live at way-interior nodes** (437 T-stems + 157 X-crossings) and therefore
get **no junction, no pad, and no trim** — the crossing street's carriageway *and its
footpath* are swept straight across the through street. On top of that, **76 % of the
"roads" we sweep are pedestrian ways** (791 of 1041): 119 of them are `footway=crossing`
(ribbons laid *across* the carriageway — literally the cross in the screenshot) and 299
are `footway=sidewalk` (a second sidewalk laid *on* the framed one). `junctions.py` is
not the main culprit; it is being handed an impossible graph.

**Flicker is not one bug, it is the surface architecture.** Every ground surface is a
*separate mesh floated a few centimetres over the one below*: markings +5.5 cm, decals
+2.2 cm, junction pad +1.5 cm, area polygons +5…11 cm (plus 6 mm per-polygon nudges),
plaza slabs +14 cm, and the terrain sunk −18 cm to get out of the way. Any depth
imprecision, any camera motion, any grazing angle and the stack trades pixels — that is
the shimmer. The v0.8 pass reduced the symptom; it did not remove the cause. Measured
now: **72 cross-object coplanar samples + 41 intra-object coplanar samples** (the
existing audit deliberately skipped intra-object pairs — [test_surface_audit.py:89](../test_surface_audit.py#L89)
— which is why it reported "fixed") **+ 306 samples of greenery/area drawn over a road
surface**, and **22 % of all ribbon centreline samples sit inside another unrelated
ribbon's finished footprint**.

The fix for both is structural, not another offset constant:

1. **Fix the graph** (split ways at shared nodes, classify pedestrian ways) so every
   intersection is a junction.
2. **Build junctions from a modular kit** (one canonical builder per family, a fixed part
   vocabulary, real kerb-return radii, welded mouths, junction-owned markings).
3. **One owner per square metre** (`surface.py` raster authority) — no surface may be
   emitted where another surface already owns the ground.
4. **Stop stacking**: paint becomes *coplanar inset faces of the surface it is painted
   on*, land cover becomes a *terrain material mask*, not lifted geometry.

---

## 1. Measured baseline (reproduce before touching code)

Numbers below are what the next pass has to beat. All from the 400 m Prague tile, all
produced by the Phase A tools, which are now in the repo:

```
python3 tools/diag_topology.py --json baseline_topology.json          # §1.1
blender -b prague400.blend --python test_surface_audit.py -- 3 200 --json a.json  # §1.2
blender -b prague400.blend --python test_flicker.py -- 6 --json f.json            # §1.3
```

### 1.1 Graph / topology (`tools/diag_topology.py`)

| Metric | Value | How |
|---|---|---|
| ways parsed as roads | 1041 | 712 footway, 154 residential, 79 pedestrian, 50 service, 46 living_street |
| pedestrian-class ways swept as ribbons | 791 (76 %) | `footway`/`pedestrian`/`path`/`steps`/`cycleway` |
| … of which `footway=crossing` | **119** | ribbons **across** the carriageway (counted from raw tags; `parse` drops them) |
| … of which `footway=sidewalk` | **299** | ribbons **alongside**, on top of the framed sidewalk |
| junction nodes roadnet can see (endpoint-only) | 626 | |
| intersections at way **interior** nodes (invisible) | **594** | 437 "way ends on another way's interior" + 157 "both ways pass through" |
| … drivable × drivable among them | 46 | the ones a driver notices immediately |
| junctions actually built | 181 | 14 with ≤1 arm (octagon blob fallback), 32 with pad < 8 m² |
| **junction pads whose ring self-intersects** | **14** | the hooks/spikes/floating slivers, measured |
| junction pairs closer than 20 m | 77 | should be one compound junction |
| junctions with two arms < 25° apart | 8 | source of the needle-shaped pad spikes |
| ribbon stations inside an **unrelated** ribbon's frame | **22.34 %** (3486/15601) | footway×residential 1828, footway×footway 524, footway×living_street 303, residential×residential 231 |

### 1.2 Surface stack (`test_surface_audit.py`, 17 689 samples, 3 m grid, ±200 m)

| Metric | Value | Note |
|---|---|---|
| coplanar (<3 cm) across **different** objects | 72 (0.41 %) | the only number the old audit reported |
| coplanar (<3 cm) **inside one** object | **41 (0.23 %)** | new — the merged `Roads` mesh overlapping itself |
| any two surfaces within 5 cm | 144 (0.81 %) | still fights beyond ~100 m |
| **two paved surfaces stacked within 0.5 m** | **352 (1.99 %)** | duplicated pavement: `Areas:paver ↔ Junctions:asphalt_old`, `Roads:curb ↔ Roads:paver` |
| greenery/area over a road surface (<25 cm) | **306 (1.73 %)** | PLAN §4.2 claimed 1 |
| overlapping area polygons | 28 of 66 pairs | 20 plaza×plaza (stacked raised slabs) |

### 1.3 On-screen z-fighting (`test_flicker.py`, 6 driver poses, 960×540, 3 cm dolly)

**Mean 27.0 ppm of frame (0.0027 %).** Worst pose ~90 ppm.

*Methodology note — the first version of this test over-reported by ~20×.* It flagged any
two surfaces within a fixed 4 cm along the ray, which (a) called every pair of adjacent
building walls a z-fight even when they were 4 cm apart and resolving perfectly at 30 m,
and (b) counted every place two surfaces merely *meet at an edge* (a wall standing on a
pavement). The discriminator now needs both:

* depth gap smaller than the depth buffer can resolve **at that distance**
  (`z²(1/near − 1/far)/2²⁴`, floor 2 mm) — so the window is 0.5 mm at 10 m and 24 mm at
  200 m, which is what actually fights;
* surface normals within 30° — coplanar surfaces fight, corners do not.

Ranked by contested pixels under the corrected rule:

| Pixels | Fighting pair | Cause |
|---|---|---|
| 23 | `building_wall ↔ curb` | **building footprints sit inside the road frame** — the wall is a couple of cm from the kerb's vertical face. New finding, F12. |
| 14 | `asphalt ↔ terrain` | conformed ground against the carriageway edge |
| 13 | `building_wall ↔ metal_dark` | balcony rails against the facade |
| 10 | `paver ↔ terrain` | plaza/paver slab against the ground |
| 5 | `leaves ↔ terrain`, `curb ↔ paver` | shrub cards on the ground; plaza against the kerb |
| 4 | `grass ↔ paver` | area polygon against a plaza slab |

The party-wall defect (F11) was real — `building_panel ↔ building_wall` was the single
largest *pair* at 846 pixels under the old rule and disappears completely once footprints
are inset — but the headline "46 % of contested pixels" came from the over-reporting
window and should be read as "the largest pair, ~30 % of the corrected total".

Top coplanar offenders in the static audit: `Areas:curb ↔ Junctions:sidewalk`,
`Junctions:asphalt_old ↔ Roads:concrete`, `Roads:concrete ↔ Roads:paver`,
`Roads:paver ↔ Roads:sidewalk`. Top greenery-over-road: `Areas:paver over
Junctions:asphalt_old` (plaza slab over the junction), `Areas:grass over Roads:curb`.

### 1.4 What the renders show (top-down + driver eye, one 4-arm residential junction)

- The pad is a **dark `asphalt_old` patch** in a street network whose carriageways are
  `paver` — `junctions.py` hardcodes the pad material ([junctions.py:500](../citybuilder_osm/junctions.py#L500))
  while ribbons pick paver from `surface` ([profile.py:397](../citybuilder_osm/profile.py#L397)).
  In the old town every junction reads as a dark blob. This is the single most visible
  thing in the reported screenshot.
- Corner bands **kink, hook and pinch to zero**: the band is a variable offset of the
  *filleted* pad ring ([junctions.py:387](../citybuilder_osm/junctions.py#L387)), and
  `offset_polyline_var` self-intersects on tight fillets → rectangular jogs, stray
  disconnected pavement rectangles, grass wedges reaching the asphalt.
- Zebras **do not span the carriageway**: stripe count is `max(3, (w−2)/1.6)` at 1.6 m
  pitch ([junctions.py:466](../citybuilder_osm/junctions.py#L466)) = 4.8 m of paint on a
  7 m road, so ~1.1 m of bare asphalt at each kerb. Stop bars cover only a **quarter** of
  the road ([junctions.py:475](../citybuilder_osm/junctions.py#L475)).
- The mouth has a **1.5 cm lip** (`PAD_LIFT`) and the pad is a *plane* while the ribbon is
  *crowned* (2 % × half ⇒ up to 7 cm at the centreline), so the driving surface steps at
  every entry and the shading breaks along the seam.
- The right kerb in the driver shot is a **staircase of three stacked concrete slabs** —
  that is a `footway=sidewalk` ribbon on top of the framed sidewalk on top of the verge.
- Draped area polygons show as **tone patchwork with straight diagonal seams** (the
  red-green cut boundaries) over a terrain that is already grass-textured.

---

## 2. Problem 1 — junctions

### 2.1 Root causes, in the order they must be fixed

| # | Cause | Where | Consequence |
|---|---|---|---|
| J1 | Junctions are detected from way **endpoints** only | [roadnet.py:120-145](../citybuilder_osm/roadnet.py#L120) | 854 intersections have no pad and no trim; stems and their footpaths run over the through street |
| J2 | `footway`/`crossing`/`sidewalk` subtags are **discarded at parse** | [overpass.py:269-295](../citybuilder_osm/overpass.py#L269), [overpass.py:409-414](../citybuilder_osm/overpass.py#L409) | 119 crossing ways become ribbons across the road; 299 sidewalk ways become a second sidewalk; nothing downstream can tell them apart |
| J3 | Parallel-way absorption is too weak | [roadmerge.py:174-193](../citybuilder_osm/roadmerge.py#L174) (`COVERAGE 0.6`, `SIDEPATH_EXTRA 6.0`, only `cycleway`/`footway`, never `pedestrian`) | absorbed 104 of ~400 candidates → 22 % of ribbon length overlaps another ribbon |
| J4 | Pad material hardcoded `asphalt_old` | [junctions.py:500](../citybuilder_osm/junctions.py#L500) | dark patch at every junction of a paved/cobbled street |
| J5 | Pad floats over the ribbon ends and is a plane, not a crowned surface | `PAD_LIFT` [junctions.py:30](../citybuilder_osm/junctions.py#L30), `pad_plane` [junctions.py:155](../citybuilder_osm/junctions.py#L155) | 1.5 cm lip + up to 7 cm crown mismatch at every mouth; seam shading; z-fight risk |
| J6 | Corner bands are variable offsets of a filleted ring | [junctions.py:387-419](../citybuilder_osm/junctions.py#L387) | kinks, hooks, zero-width pinches, floating slivers, grass reaching the asphalt |
| J7 | Kerb-return radius is `0.42 × min(width)`, 1.2–6 m | [junctions.py:40](../citybuilder_osm/junctions.py#L40) | 2.9 m on a 7 m street — half of a real urban return; corners read sharp and undriveable |
| J8 | Degenerate families fall back to an octagon disc | [junctions.py:310](../citybuilder_osm/junctions.py#L310) | 15 asphalt blobs with no arms; 32 pads < 8 m²; two pads 1.2 m apart |
| J9 | Shallow-angle wedge intersections are unbounded in shape | [junctions.py:284-302](../citybuilder_osm/junctions.py#L284) | needle spikes of asphalt into the leg (8 junctions here) |
| J10 | No junction semantics at all | — | no stop line per approach, no give-way, no turn arrows, no curb ramps, no islands, no signals, no roundabouts |

### 2.2 The kit — answer to "should we use an asset library?"

**Recommendation: a procedurally generated kit with a fixed part vocabulary, plus
optional instancing of repeat junctions. Not imported static tiles.**

Static modular road kits (Kenney, Quaternius, KitBash-style) are built on a grid: fixed
90° legs, fixed lane widths, fixed corner radii. This tile alone has legs at arbitrary
bearings (8 junctions with < 25° between legs), leg widths from 2 m to 14 m, 5–7 legs at
one node, and mixed asphalt/cobble surfaces. Dropping tiles in means either **snapping the
city geometry to the tile** (the map stops being Prague) or **leaving wedge gaps to patch**
(worse than today). So we take the part of a kit that actually makes junctions look
clean — *a small fixed vocabulary of parts, one canonical builder per family, identical
dimensions every time* — and generate it to the measured leg geometry.

Where third-party CC0 assets *do* help and should be used: **decal content**, not
geometry — turn arrows, zebra/ladder patterns, "STOP", bus-lane glyphs, patch/crack
overlays (ambientCG + Kenney road textures are already CC0 and `texcache.py` already
knows how to fetch and cache). Geometry stays procedural.

**Optional modularity win (Phase C6):** cache junctions by
`(family, sorted[(class, width, bearing→1°)])`. Identical junctions — common in grid
cities, rare in Prague — are built once and linked as instances, and the cache can be
saved as a `.blend` asset library so an artist can hand-fix one `cross_7x7_90` and have
every instance inherit it.

### 2.3 Families

Classified in `roadnet` from leg count and bearings, built by one function each:

| Family | Trigger | Build |
|---|---|---|
| `stub` | 1 leg (dead end, or all other legs internal) | turning head / cul-de-sac cap sized to the leg; **no** octagon disc |
| `link` | 2 legs, not a pass-through (width/class change) | cross-section **transition taper** over `max(6 m, 3 × Δhalf)`; no pad, no crossing |
| `tee` | 3 legs, one near-through pair (\|dir_a × dir_b\| < 0.12) | 2 kerb returns + 1 straight kerb along the through side |
| `wye` | 3 legs, no through pair | 3 kerb returns, radii from the *bisector* angle |
| `cross` | 4 legs, two through pairs | 4 kerb returns |
| `multi` | 5+ legs, or any pair < 25° | central island / mini-roundabout; legs channelised; **no needle wedges** |
| `roundabout` | OSM `junction=roundabout` ring | annular carriageway, central island, splitter islands, yield lines |

### 2.4 Geometry — welded, crowned, no lift

The pad stops being "a polygon floated above trimmed ribbons" and becomes three welded
zones:

```
leg ribbon ──► [ leg apron ] ──► [ core TIN ] ◄── [ leg apron ] ◄── leg ribbon
                    ▲                                    ▲
              kerb return ─────── kerb return ───────────┘
```

1. **Leg apron** — a regular *lateral × station* strip (same generator shape as
   `profile._top_strip`) from the ribbon's exact end cross-section to the core boundary.
   Its first station **reuses the ribbon's end vertices verbatim** (weld: max error
   0 mm, not 1.5 cm), so crown, superelevation and elevation continue through the mouth.
   Because it is a regular grid, **all approach paint is an inset face of it** (§4.3).
2. **Core TIN** — the polygon left in the middle, tessellated with boundary z taken from
   the apron edges and an inverse-distance blend inside, so the crown dies smoothly to a
   flat centre instead of stepping. `pad_plane()`'s least-squares plane becomes the
   *fallback* for cores with < 3 boundary edges.
3. **Kerb return** — the corner between two adjacent legs is a **circular arc tangent to
   both legs' frame edges** (3-centre curve where the angle is < 70° or > 110°), not an
   offset of a filleted ring. Tangency is what removes the kinks; the carriageway edge,
   kerb face, kerb top, footpath and skirt are then *parallel offsets of that arc*, so
   every band keeps its exact preset width all the way round (±1 mm assert).

**Return radii by leg-class pair** (min of the two legs, metres) — replaces `0.42 × w`:

| class | R |
|---|---|
| motorway / trunk / primary | 9.0 |
| secondary | 8.0 |
| tertiary / unclassified | 6.0 |
| residential / living_street | 5.0 |
| service | 3.0 |
| footway / path / pedestrian | 1.5 |

Clamped to fit: `R ≤ 0.42 × distance between the two legs' frame edge intersection and
the junction centre`; below `R_min = 1.5 m` the corner degrades to a chamfer (still
tangent). Skew corners (< 45°) get the 3-centre curve so the driver's turn path stays
inside the carriageway.

### 2.5 What the driver has to see — and the geometry that delivers it

| Driver cue | Requirement |
|---|---|
| No bump entering the junction | welded mouth, crown continuity (§2.4) |
| A corner you can turn at 15–20 km/h | return radius table, tangent arcs, 3-centre on skew |
| Knowing where to stop | **stop bar spanning the whole approach half** (0.5 m thick, 0.2 m clear of the kerb, 0.15 m clear of the centre line), 1.0 m before the zebra |
| A crossing that reads as a crossing | zebra **spanning the full carriageway**: 0.5 m stripes at 1.0 m pitch, 3.0 m deep, 0.3 m edge margin — replaces the current 4.8 m-of-7 m paint |
| Priority you can read | give-way triangles / dashed yield line on minor legs; junction box on `multi` |
| Where to go | turn arrows per approach lane from OSM `turn:lanes` (fallback: straight, or straight+right on a `tee` stem), 4.5 m long, 12–25 m before the stop bar |
| A kerb that behaves | curb ramp (drop to 2 cm over 1.2 m) + tactile pad wherever a zebra meets a corner |
| Something above the road | signal mast / stop sign / lamp anchors emitted per leg for `props_gen` |
| Consistent surface | pad material = the **dominant leg surface** (paver when ≥ half the legs are paved), wear variation from `matlib` |

### 2.6 Topology work that must land first

- **`waysplit.py` (new, pure):** split every road way at every node it shares with another
  road way (`node_ids` is already carried — [overpass.py:284](../citybuilder_osm/overpass.py#L284)).
  Deterministic; keeps `parent_id` + `part` index so the export can still emit
  `road_<id>` (`road_<id>_<k>`) and `landmarks_gen`/`roadmerge` can regroup. Expected:
  937 → ~2500 segments, 181 → ~700 junctions.
- **Pedestrian-way classification at parse:** carry `footway`, `cycleway`, `crossing`,
  `crossing:markings`, `junction`, `turn:lanes`, `sidewalk`. Then:
  `footway=crossing` → a **crossing hint** consumed by the junction that owns it (never a
  ribbon); `footway=sidewalk` → dropped when its host has a framed sidewalk, kept as a
  real path when the host is frameless; free-standing paths (park, alley) stay ribbons.
- **Junction clustering:** merge junction nodes within `max(6 m, 0.9 × (r_a + r_b))` into
  one compound junction (fixes 80 pairs < 20 m, and dual-carriageway crossings).
  `elevation.solve` already produces `alias`/`clusters`; extend rather than duplicate.
- **Frame-overlap resolution:** raise `roadmerge` recall (include `pedestrian`, lower
  `COVERAGE` to 0.5 with a length floor, widen `SIDEPATH_EXTRA` to the host's frame half,
  match against the *frame* rather than the centreline gap) and let the surface authority
  (§3) drop what survives.

---

## 3. Problem 2 — flicker, and the "cleaning algorithm"

### 3.1 Root causes

| # | Cause | Where | Evidence |
|---|---|---|---|
| F1 | Paint is floating geometry, not part of the surface | `Y_MARK 0.055` [profile.py:38](../citybuilder_osm/profile.py#L38), `MARK_LIFT 0.07` [junctions.py:31](../citybuilder_osm/junctions.py#L31), `DECAL_LIFT 0.022` [decals.py:33](../citybuilder_osm/decals.py#L33) | stripes read as raised slabs at driver height; the classic z-fight/shimmer pair |
| F2 | Land cover is duplicate lifted geometry over a terrain that already has the same material | `AREA_LIFT` [build.py:34](../citybuilder_osm/build.py#L34), `_subdivided_area` [build.py:246](../citybuilder_osm/build.py#L246) | 797 greenery-over-road samples; tone patchwork with diagonal cut seams; 28 overlapping area pairs |
| F3 | Overlapping ribbons inside one merged mesh | §1.1 (22 %) | 149 intra-object coplanar samples; the staircase kerb in the driver shot |
| F4 | Plaza slabs stack on each other and on junction pads | `PLAZA_H` [build.py:32](../citybuilder_osm/build.py#L32), plaza prism [build.py:660-674](../citybuilder_osm/build.py#L660) | 20 plaza×plaza overlaps; `Areas:paver over Junctions:asphalt_old` ×88 |
| F5 | Terrain sunk 18 cm under the whole road apron | `ROAD_SINK` [build.py:27](../citybuilder_osm/build.py#L27), [terrain.py:45](../citybuilder_osm/terrain.py#L45) | a workaround for coplanarity that leaves ground 18 cm below the kerb and forces the area lifts |
| F6 | Alpha-clipped grass cards under EEVEE Next dithered transparency | [matlib.py:1028-1037](../citybuilder_osm/matlib.py#L1028) | 5047 tufts × 2 quads; dither noise **is** perceived texture flicker while the camera moves |
| F7 | Smooth shading + ear-clip fan triangulation on flat surfaces | [build.py:148-156](../citybuilder_osm/build.py#L148) | shading bands across the pad and terrain that swim under motion |
| F8 | Bevel modifier applied to the paint objects too | `BEVEL_TARGETS` [build.py:57](../citybuilder_osm/build.py#L57) (collection-level, catches `Markings`, `Road Decals`) | 3 mm bevel on a 10 cm strip = edge sparkle |
| F9 | Tiling detail at grazing angles | terrain UV = metres/8 [terrain.py:32](../citybuilder_osm/terrain.py#L32) | moiré that reads as flicker at 50 m+ |
| F10 | The audit that was supposed to catch all of this ignored intra-object pairs | [test_surface_audit.py:89](../test_surface_audit.py#L89) | measured "fixed" while 41 samples and 22 % overlap were live |
| F11 | **Adjacent buildings share a party wall** → two coplanar back-to-back wall faces | raw OSM ring into `geom.add_prism`, [roofs.py:600-612](../citybuilder_osm/roofs.py#L600) | Largest single fighting pair on screen (§1.3). **Fixed in Phase B**: `geom.offset_ring(ring, −BUILDING_INSET)` in [build.py](../citybuilder_osm/build.py) insets every footprint 2 cm, so neighbours keep a 4 cm cavity |
| F12 | **Building footprints sit inside the road frame** — the wall ends up a couple of cm from the kerb's vertical face | OSM building lines vs `profile.frame_half`, nothing arbitrates | now the top fighting pair (23 px). The surface authority must arbitrate: a building owns its footprint and the footpath band is clipped to what is left |

### 3.2 Rule: one owner per square metre — `surface.py` (new)

A single authority, built once per build, that everyone consults:

```
owner_at(x, y) -> uint8          # priority raster, 0.5 m cells, bytearray
height_at(x, y) -> z             # the owning surface's height
PRIORITY = water 1 < terrain/cover 2 < plaza slab 3 < footpath 4 < carriageway 5 < junction 6 < paint 7
```

Built by scanline-filling: water rings, cover rings, plaza rings, then every ribbon quad
strip (from `profile.frame_half`), then every junction apron/core/return polygon.
Higher priority overwrites lower — deterministically, in that order.

This one raster **replaces** `build.pavement_mask` ([build.py:198](../citybuilder_osm/build.py#L198)),
`build.plaza_index` ([build.py:164](../citybuilder_osm/build.py#L164)), the area-cut mask
argument of `_subdivided_area`, and `vegetation`'s `blocked=`/`inset_of=` — four
approximations of the same question, each with its own margin, replaced by one answer.
Cost estimate: radius 500 → 2500² = 6.25 MB bytearray, ~25 k quads scanline-filled,
well under a second in pure Python with slice fills.

It also gives us, for free: the **cover mask image** (§3.4), the verge/vegetation mask,
the decal placement test, and a `surface_mask.png` for the game export.

### 3.3 Rule: no two surfaces at the same height — remove the stack

| Now | Becomes |
|---|---|
| markings mesh at surface +5.5 cm | **inset faces of the ribbon/apron itself** — the marking laterals are added to the strip's lateral list and dash boundaries to its station list, so paint shares vertices with the asphalt. Zero offset, zero z-fight, correct at any grazing angle. |
| junction markings at pad +7 cm | inset faces of the **leg apron** strip (§2.4) — same mechanism |
| decals at +2.2 cm | inset faces where the host strip allows; otherwise a *material-level* mask on the host (no geometry) |
| pad at +1.5 cm over the ribbon ends | welded (§2.4); `PAD_LIFT` deleted |
| area polygons at +5…11 cm (+6 mm nudges) | **terrain material mask** (§3.4); geometry deleted for grass/park/forest/sand |
| plaza prisms stacking | union overlapping plaza rings first; one slab per connected component; slab bottom follows `surface.height_at` |
| terrain sunk 18 cm everywhere near a road | sink stays **only under the carriageway** (never visible); beyond the frame edge the ground is conformed **flush with the back of the footpath** (road z + `CURB_H` − 2 cm), which is where real ground meets a sidewalk. Removes the hidden 18 cm cliff *and* the reason area lifts existed. |

### 3.4 Land cover as a terrain mask, not geometry

Rasterise cover rings (grass / park / forest / sand) from the same authority raster into
a packed RGBA image (≤ 2048², ~0.5 m/px at radius 500), pack it into the .blend, and
sample it in the terrain material with the existing planar UVs
([terrain.py:136](../citybuilder_osm/terrain.py#L136)). Cover blends by mask weight;
roads and plazas are *holes* in the mask by construction, so **grass can no longer be
drawn over a road at all** — the failure mode disappears rather than being cut away.
Keep real geometry only for **water** (own level, runs under bridges) and **plaza slabs**
(a genuinely raised surface).

Bonus: the same mask drives kerb-line dirt, verge wear and the wet-road puddle mask that
PLAN §7 Tier 1 wants.

### 3.5 Renderer / material hygiene

- **Grass tufts → opaque geometry.** Three crossed tapered quads with no alpha, ~1/3 the
  card count, LOD-culled beyond 60 m. Removes the dither-noise class entirely (F6).
  Keep the alpha card as an option for Cycles hero renders.
- **Shading policy per surface class:** flat shading on planar strips and the core TIN,
  smooth only across stations (crown/superelevation) and around kerb-return arcs; sharp
  marks at every band seam. Kills the swimming shading bands (F7) without bringing back
  the "navy stripe" Fresnel artifact the smoothing was added for.
- **Bevel targets by object, not collection:** exclude `Markings`, `Road Decals`, `Verge *`
  (F8); keep kerbs, walls, slabs.
- **Distance detail fade:** `Camera Data → View Z Depth` mixes detail albedo/normal toward
  its average past ~40 m on terrain, asphalt and paver (F9).
- **Clip planes** already correct (`VIEW_NEAR 0.4`); add an assert in the audit so a
  factory-startup viewport can't silently reset them.

---

## 4. Phases

Each phase ends green: pure-module self-tests, the headless matrix, and the audit gate.

### Phase A — instrumentation (0.5 session) — **done**

- [x] `tools/diag_topology.py`: the §1.1 report (interior-node intersections, frame-overlap
      %, junction family histogram, degenerate/self-intersecting pads) on live or cached
      Overpass data, table + JSON + `--gate`.
- [x] `test_surface_audit.py` upgraded: intra-object pairs counted (the `o0 == o1` skip is
      gone), 5 cm window, `DOUBLE_PAVE` metric, clip-plane check, JSON + `--gate`.
- [x] `test_flicker.py` (new): Workbench material-ID renders at 6 driver poses, 3 cm
      camera dolly, and a ray-cast discriminator that separates real z-fighting from
      silhouette parallax. Reports ppm of frame **and the fighting material pairs** —
      which is how F11 (party walls) and F12 (buildings inside the road frame) were
      found at all.
- [ ] Wire all three into `test_headless.py` as gates (after Phase B, when the numbers
      are meant to be green).

### Phase B — topology (1 session) — **done**

1. [x] `overpass.py`: carries `footway`/`cycleway`/`path` sub-kind (`path_kind`),
       `crossing_style`, `junction_tag`, `sidewalk_tag`, `turn_lanes`.
2. [x] `pathpolicy.py` (new, pure): crossings become `graph["crossings"]` paint records,
       refuge islands and access aisles are dropped, orphan pavements flagged.
3. [x] `roadmerge.py` recall: adaptive station sampling (a 12 m pavement produced 2
       probes and was never even tested), `pedestrian` allowed as a host, frame-relative
       gap bound for tagged pavements, pooled any-host coverage for corner pieces, and a
       "fully buried in street frames" rule that catches kerb links whatever their
       bearing. 104 → **210** parallel ways absorbed.
4. [x] `waysplit.py` (new, pure): ways cut at shared nodes, tier-gated so a footpath
       cannot shred a street; roundabout rings opened at a leg node.
5. [x] `roadprep.py` (new, pure): the one pre-pass, in the one correct order — the drops
       must happen *before* the split or every zebra node becomes a junction.
6. [x] `roadnet.py`: junction consolidation on **pad reach** (widest incident frame half),
       replacing the carriageway-sized disc that left 20 cm ribbons between touching pads.
7. [x] `build._export_payload`: split parts stitched back into one road per OSM way, so
       game ids stay `road_<osm id>`.

**Measured (Prague 400 m, all by the Phase A tools):**

| Metric | Before B | After B |
|---|---|---|
| intersections at way-interior nodes | 594 | **19** |
| ribbon stations inside an unrelated frame | 22.34 % | **6.27 %** |
| parallel ways absorbed | 104 | 210 |
| crossings turned into paint | 0 | 119 |
| junctions | 181 | 293 (real ones now exist) |
| junction pads with ≤1 arm | 14 | 8 |
| junction pads colliding | — | 64 |
| coplanar samples, cross-object | 72 | **43** |
| coplanar samples, intra-object | 41 | **2** |
| any two surfaces within 5 cm | 144 | **53** |
| two paved surfaces within 0.5 m | 352 | **220** |
| greenery over road | 306 | 273 |
| on-screen z-fight (corrected metric) | 27.0 ppm | **16.4 ppm** |
| build time (400 m, LOW, no textures) | 3.1 s | 3.1 s |

The 19 remaining interior intersections are ways that touch without sharing a node (OSM
data error) or across a layer change — geometric, not topological, so they belong to the
surface authority in Phase D. Frame overlap is now dominated by genuinely overlapping
*drivable* stubs and orphan pavements with no host in the scene; clipping, not merging, is
the right tool, which is also Phase D.

### Phase C — junction kit v2 — **core done** (islands/roundabouts/arrows pending)

1. [x] `junction_kit.py` (new, pure): `family_of`, `mouth_corners`, `kerb_return`,
       `apron`, `surface_fn`, `offset_corner`, `_corner_band`, `_turning_head`,
       `pad_material`, `merge_parallel_legs`. 13 self-tests.
2. [x] `junctions.build_junction(j, kit=True)` is a dispatcher; the v0.8 pad is kept as
       `_build_junction_v08` for A/B renders and still carries its own tests.
3. [x] `roadnet`: `RETURN_ROOM` — the trim now also leaves the straight a tangent arc
       needs (carriageway wedge + 0.8 R, capped at 1.6 frame halves). Without it a 5 m
       design radius clamped to 2.2 m on a 7 m street, which is a notch, not a corner.
4. [x] `roadnet`: junction consolidation is now **road-based** — two junctions merge when
       their own trims plus `MIN_KEEP` exceed the length of the road joining them, i.e.
       when no ribbon can survive between them. A radius rule cannot express that (a pad
       reaches far along its arms and hardly at all sideways).
5. [x] Pad material from the legs (`paver` in a cobbled old town, not `asphalt_old`).
6. [x] `profile.approach_markings` (§2.5): full-width zebra (0.5 m stripes at 1.0 m
       pitch, 3 m deep, 0.3 m kerb clearance) + a stop bar across the whole approach
       half, both on the ribbon so they land on its crowned graded surface; OSM
       `footway=crossing` records drive presence and style.
7. [x] `merge_parallel_legs`: legs leaving within 20° are one leg for the ring walk.
8. [ ] Islands on skew/multi legs, mini-roundabouts, turn arrows from `turn:lanes`, curb
       ramps + tactile pads, junction instancing cache.

**Measured (Prague 400 m, `tools/diag_topology.py`):**

| Metric | v0.8 pad | Kit |
|---|---|---|
| pad rings that self-intersect | 22 | **0** |
| pads needing a convex-hull fallback | n/a | **4** of 275 |
| pads too small for their legs | 47 | **6** |
| pad ↔ ribbon weld error | 15 mm + up to 70 mm crown mismatch | **0.000 mm** |
| kerb band width error around a corner | up to 100 % (pinches) | **0.000 mm** |
| kerb returns built | 0 (fillets only) | **620** (44 below 1.2 m, all footpath corners) |
| junctions | 293 | 275 (road-based merge) |
| coplanar samples, cross-object | 43 | **21** |
| coplanar samples, intra-object | 2 | **1** |
| any two surfaces within 5 cm | 53 | **33** |
| on-screen z-fight | 16.4 ppm | **16.1 ppm** |
| build time | 3.1 s | 3.6 s |

### Phase D — surface authority + paint (1 session)

1. `surface.py` raster + priority; retire `pavement_mask`, `plaza_index`, veg masks.
2. Cover mask image + terrain splat; delete lifted cover geometry; plaza union.
3. Paint as inset faces (ribbon, apron); delete `Y_MARK`, `MARK_LIFT`, `PAD_LIFT`,
   `DECAL_LIFT` floats.
4. Terrain conform v2 (sink under carriageway only, flush with footpath back edge).
5. Delete `AREA_LIFT`, `AREA_LIFT_STEP`, `PLAZA_MAX_TILT` tuning constants.

### Phase E — renderer hygiene (0.5 session)

Opaque tufts + LOD; shading policy; bevel target list; distance detail fade; clip assert.

### Phase F — validation & docs (0.5 session)

Audit + flicker detector re-run and recorded; driver-eye turntable at one junction of
every family (`tee`, `wye`, `cross`, `multi`, `roundabout`, `stub`); before/after sheet in
`renders/`; PLAN §4 and SPEC.md updated with the new contracts (`waysplit`, `surface`,
`junction_kit`); `test_headless` scenarios re-run for Prague / London / Golden Gate.

---

## 5. Acceptance gates (hard numbers)

| Metric | Now | Gate |
|---|---|---|
| intersections at interior nodes with no junction | 854 | **0** |
| ribbon samples inside an unrelated ribbon's frame | 22.08 % | **< 0.5 %** |
| coplanar samples, cross-object (3 cm) | 165 | **≤ 10** |
| coplanar samples, intra-object (3 cm) | 149 | **≤ 10** |
| greenery/area over a road surface | 797 | **0** |
| material-flip pixels on a 3 cm dolly | not measured | **< 0.01 %** of frame |
| junction pads with ≤ 1 arm / area < 8 m² | 15 / 32 | **0 / 0** |
| junction pairs < 20 m apart | 80 | **0** (merged) |
| pad rings that self-intersect | not measured | **0** |
| mouth weld error (pad vertex vs ribbon end vertex) | 1.5 cm + crown | **0 mm** |
| kerb band width deviation around a return | up to 100 % (pinches) | **± 1 mm** |
| zebra coverage of carriageway width | 69 % (4.8 m of 7 m) | **≥ 94 %** |
| build time, Prague 400 m LOW, textures off | 3.1 s | **< 15 s** |
| pure-module self-tests | 14/14 | 14/14 + new suites green |

---

## 6. Risks & rollback

- **Way splitting changes road identity** → keep `parent_id`/`part`; `_export_payload`
  regroups parts into one `road_<id>` with a concatenated centreline; `landmarks_gen`
  already works on multi-way runs (`lm["road_idxs"]`).
- **Junction count ×4** → elevation solve and junction build both grow; measure in Phase B
  before Phase C; junction geometry is small (a pad is ~60 faces).
- **Cover-as-mask loses hard cover boundaries at low terrain resolution** → boundary
  sharpness comes from the *mask image* (0.5 m/px), not the mesh, so the grid stays coarse;
  refine the terrain grid only where a cover boundary coincides with a slope break.
- **Inset paint constrains tessellation** → paint laterals/stations must be inserted
  without breaking the crown sampling (`_surf_z` is analytic, so any station works) and
  without exploding face counts: cap inserted stations per segment, and skip paint below
  a minimum length (the current `_mark_strip` 0.05 m guard generalises).
- **Removing `PAD_LIFT`/`AREA_LIFT` could re-expose coplanarity if a phase lands
  half-done** → land D1 (authority) before D2/D3, and keep the gates as a commit gate, not
  a review note.
- **Rollback:** every phase is additive behind a param — `split_ways`, `junction_kit`,
  `surface_authority`, `cover_as_mask` default on, flip off to get v0.8 behaviour for
  comparison renders.

---

## 7. Explicitly out of scope here

Buildings, roofs, facades, landmarks, props, trees beyond the tuft/LOD change, textures
beyond the cover mask and the distance fade, export formats, UI. PLAN §6 phases 3–6 are
untouched; PLAN §7 Tier 1 items 1.2/1.4/1.5 are absorbed by Phase C and should be struck
from that list when this lands.
