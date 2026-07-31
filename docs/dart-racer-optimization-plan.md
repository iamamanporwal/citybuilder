# Dart Racer runtime optimization plan — 20 FPS → 60 FPS

**Status:** **P1 implemented and measured. P2 partially implemented. P0, P3–P6 outstanding.**
See [§10 Implementation log](#10-implementation-log) for what shipped and the
before/after numbers, which replace the predictions in §4.
**Scope:** making a CityBuilder map bundle (browser export *or* Blender add-on export) run
at 60 FPS in a browser-based driving game, and shrink the download that precedes it.
**Companion doc:** [dart-racer-render-fidelity-plan.md](dart-racer-render-fidelity-plan.md)
covers the *"textures don't render right"* half. Perf and fidelity share a pipeline, so the
two plans share Phase 0 and the bake step — read both before scheduling.

---

## 0. What was measured, and what was not

Everything numeric below was measured on a real artifact in this repo:

```
python experiment-blender-plugin/citybuilder_osm/glbaudit.py export/star-m-sto-prague/city_scene.glb
```

That is the **browser** export of Staré Město, Prague (~2.9 × 2.8 km bounds).

**It is not the file you imported.** You imported the **Blender add-on** export, which is
not in the repo and which goes through a completely different material path
(`bakelib.bake_scene` → baked image textures, ~70 materials) than the browser path
(per-object canvas materials, 2382 materials). The two fail for *different* reasons:

| | Browser export (measured) | Blender export (inferred from code) |
|---|---|---|
| Dominant cost | **draw calls / material count** | **texture VRAM** |
| Secondary cost | uncompressed mesh bytes | no culling (city-wide merged meshes) |
| Shared cost | no LOD, no streaming, no instancing, no Draco, no KTX2 | same |

So **Phase 0 is not optional**: run the audit on *your* file first. Everything after Phase 1
is common to both paths; Phase 1 itself has two variants and you pick by what the audit says.

---

## 1. Diagnosis

### 1.1 Measured: `city_scene.glb` (browser export, 59.1 MB)

| Metric | Measured | Comment |
|---|---:|---|
| File size | 59.1 MB | ~53 MB of it is mesh data, only 6.0 MB is images |
| Nodes / meshes | 2 379 / 2 378 | one mesh per node — **zero mesh reuse** |
| Primitives (= draw calls) | **4 702** | this is the headline number |
| Unique materials | **2 382** | but only **42 unique images** |
| Triangles | 821 325 | *low* — geometry is not the problem |
| Vertices | 1 698 277 | 2.07 verts/tri → unwelded (a welded surface is ~0.5–0.6) |
| Bytes per triangle | ~64 | float32 POSITION+NORMAL+TEXCOORD_0, no quantization |
| Compression | none | no Draco, no meshopt, no KTX2 |
| Instancing | none | no `EXT_mesh_gpu_instancing` |
| Alpha modes | 2374 OPAQUE / 7 BLEND / 1 MASK | |

And the distribution, which is where the plan comes from:

| Primitive size | Count | Share of draw calls | Share of triangles |
|---|---:|---:|---:|
| < 200 tris (median **20**) | 4 654 | **99 %** | 15 % |
| ≥ 200 tris | 48 | 1 % | 85 % |
| single largest (terrain) | 1 | — | 182 226 tris |

> **4 654 draw calls exist to draw 126 556 triangles — an average of 27 triangles each.**
> That is the whole bug in one line.

**Consistency check.** A three.js/WebGL2 draw with a material state change costs roughly
0.01 ms of CPU on a mid-range machine. 4 702 × 0.01 ms ≈ **47 ms/frame ≈ 21 FPS**. You
measured ~20 FPS. Different machine, different loader, and the estimate is order-of-magnitude
only — but the arithmetic lands on your number without needing any other explanation, and if
the game has shadows enabled the caster pass roughly doubles it. Treat this as strong
evidence that **you are CPU-bound on draw submission, not GPU-bound on pixels or triangles.**

Why 2 382 materials for 42 images: every object gets its own material because each carries
its own `KHR_texture_transform` (UVs are in metres, so the tiling scale is per-object) and/or
its own `baseColorFactor` tint. Nothing about the *pixels* is unique. This is the single
highest-leverage fact in the document — see W1.

### 1.2 Measured: the rest of the bundle

| File | Size | Prims | Tris | Problem |
|---|---:|---:|---:|---|
| `city_collision.glb` | 18.1 MB | 15 | **575 351** | trimesh colliders; Rapier build is a multi-second main-thread stall and holds ~575 k tris resident |
| `city_surface.glb` | 0.7 MB | 6 | 37 263 | fine |
| `citymap_minimap.glb` | 0.2 MB | 5 | 8 474 | fine |
| `city_semantics.json` | 5.5 MB | — | — | one blocking `JSON.parse` on the main thread |

Also present in `manifest.json` from that build, unrelated to FPS but worth fixing because it
costs the *illusion* of performance: `17 mesh(es) contain zero-length vertex normals — will
shade black`, `14 road(s) missing colliders`, `12 junction seam(s) step more than 8 cm`.

### 1.3 Inferred: the Blender add-on export

No file to measure, but the code is unambiguous.

**Texture VRAM.** `bakelib.py` bakes every material in the library to its own image set:
`DENSITY_PRESETS = {"LOW": 128, "MED": 256, "HIGH": 384}` px/m, `MIN_RES, MAX_RES = 128, 2048`,
resolution derived per material from its tile in `TILES` (~50 entries; the module's own header
cites 67 materials on a Prague build). At the default `MED`:

- a 4 m road/ground tile → 1024²
- the 5.2 × 6.4 m facade tile → 2048²
- 3 maps per material (`basecolor` + `normal` + `orm`), sometimes 4 with `emissive`

Uncompressed on the GPU with mips, 1024² RGBA ≈ 5.3 MB and 2048² ≈ 21 MB. So:

> **~70 materials × ~3 maps × ~5.3 MB ≈ 1.1 GB of texture VRAM**, more once facades and
> roofs hit 2048. `export_image_format="AUTO"` means PNG/JPEG, which **decompress to full
> RGBA in VRAM** — the file size hides this completely. A 60 MB download can be a 1 GB
> residency.

Desktop browsers start evicting and thrashing well below that; mobile has ~256–512 MB total.
This alone produces exactly the symptom you describe: a scene that loads, looks mostly right,
and runs at 20 FPS regardless of where you point the camera.

**No culling.** `PLAN.md` §7 Tier 3 states the standing rule as *"keep one merged mesh per
material family (already the rule — hold the line)"*. For a static renderer that is correct.
For a **driving game it is actively harmful**: a mesh whose bounding sphere spans the whole
city is never frustum-culled, so 100 % of the city's geometry is submitted every frame no
matter that 95 % of it is behind the car. This rule must be replaced (W2), not held.

**No instancing.** `grep -rn "instance_collection\|EXT_mesh_gpu_instancing\|export_gpu_instances"`
over `citybuilder_osm/*.py` returns nothing. `PLAN.md` line 149 describes trees as instanced
via `collection_instance` or geometry nodes, but the shipped path merges real geometry
(`vegetation.py` builds crossed alpha cards into merged meshes). Every tree, lamp, sign and
grass tuft is unique geometry in the GLB.

**Not compressed.** `draco: bpy.props.BoolProperty(default=False)` — off by default.

### 1.4 Root causes, ranked

| # | Root cause | Costs you | Fix |
|---|---|---|---|
| **R1** | 2 382 materials / 4 702 primitives for 42 images | ~47 ms/frame CPU | W1 |
| **R2** | ~1.1 GB texture VRAM (Blender path), no KTX2 | thrashing, mobile death | W3 |
| **R3** | No spatial partition → no frustum culling; whole city submitted every frame | 3–10× wasted work | W2 |
| **R4** | No LOD → a 2 km-distant facade shades at full cost | fill rate + draws | W4 |
| **R5** | No instancing for props/trees/grass | draws + bytes + VRAM | W5 |
| **R6** | 59 MB uncompressed, unwelded, unquantized mesh data | load time, memory | W6 |
| **R7** | Alpha-tested foliage at a grazing driver camera | fill rate | W7 |
| **R8** | 575 k-tri trimesh collider + 5.5 MB JSON on the main thread | multi-second hitches | W8 |

R1–R3 are, in combination, almost certainly the entire 20 FPS. R4–R7 are what stands between
"60 FPS on your laptop" and "60 FPS on a mid-range laptop with a full city and shadows on".

---

## 2. Budgets — the contract

Optimization without a number is a mood. These are the acceptance thresholds every phase is
measured against. Desktop target: **1080p, 60 FPS (16.6 ms), mid-range integrated/entry dGPU.**

| Budget | Desktop target | Mobile / low target | Measured today |
|---|---:|---:|---:|
| Draw calls, opaque, visible | **≤ 400** | ≤ 180 | ~4 700 (all submitted) |
| Draw calls, alpha-tested | ≤ 120 | ≤ 40 | ~1 |
| Shadow-caster draws | ≤ 250 | ≤ 80 | n/a |
| Unique materials in bundle | **≤ 40** | ≤ 40 | 2 382 |
| Visible triangles | ≤ 1.5 M | ≤ 500 k | 821 k (all submitted) |
| **Texture VRAM resident** | **≤ 192 MB** | ≤ 96 MB | ~1.1 GB (Blender path) |
| First-drivable download | ≤ 12 MB | ≤ 8 MB | 59 MB + 18 MB + 5.5 MB |
| Whole-city download | ≤ 35 MB | ≤ 20 MB | ~83 MB |
| Resident collider triangles | ≤ 250 k | ≤ 120 k | 575 k |
| Main-thread load work | ≤ 400 ms total, **no task > 50 ms** | same | multi-second stalls |
| Frame-time variance (p99/p50) | ≤ 1.4 | ≤ 1.6 | unmeasured |

Two rules that make these enforceable rather than decorative:

1. **The budget is a CI gate, not a guideline** (W9). A bundle that misses it fails the build.
2. **Never report an average frame rate.** Report p50 and p99 frame time on a fixed camera
   path. A 60 FPS average with 120 ms spikes is unshippable and averages hide it.

---

## 3. Workstreams

Ordered by measured payoff per hour. W1 and W3 are the two that matter; everything else is
what keeps them from regressing as the city grows.

### W1 — Material and primitive collapse (fixes R1)

**The unlock:** 2 382 materials reference 42 images. They differ only in
`KHR_texture_transform` and constant factors. Neither difference needs to be a material.

Steps, in order — each one enables the next:

1. **Flatten `KHR_texture_transform` into `TEXCOORD_0`.** Because every UV in this pipeline
   is already in *metres* (`bakelib` header: road sweeps `u` = lateral metres, walls `u` =
   metres along the loop, ground = planar world metres), the per-object transform is a pure
   scale/offset. Pre-multiply it into the UV accessor and delete the extension. UVs then run
   outside [0,1], which is exactly what `REPEAT` wrapping is for. This is a ~40-line custom
   `@gltf-transform` transform; there is no built-in for it. **This is the keystone step** —
   without it nothing below can merge.
2. **`dedup()`** — collapses the now-identical materials, textures and accessors. Expect
   2 382 → tens.
3. **`palette({ min: 5 })`** — folds materials that differ *only* by constant factors
   (`baseColorFactor`, metallic/roughness) into one material plus a small palette texture,
   catching the ~40 untextured colour-only materials measured above.
4. **`weld()`** — 1.70 M verts → expect ~0.6–0.9 M. Also a prerequisite for `simplify()` (W4).
5. **`join()` — but per spatial cell, never globally.** See W2; joining globally would fix
   draw calls and destroy culling. Net effect must be measured as *draw calls at the p99
   camera position*, not draw calls in the file.
6. **`prune()`** — drop orphaned accessors/materials/textures left behind.

All six exist in `@gltf-transform/functions@4.4` (already a dependency — confirmed:
`dedup join palette prune simplify weld quantize instance textureCompress draco meshopt
partition flatten`), and `tools/bake-glb.mjs` already runs `dedup, prune, weld, join`. W1 is
mostly **extending an existing tool**, not writing a new one.

**Expected:** 4 702 → **< 600** draw calls in the file, and < 400 submitted after W2.
This is the change that takes you from 20 FPS to playable, on its own.

### W2 — Spatial partition, so culling can work (fixes R3)

Replace *"one merged mesh per material family"* with *"one merged mesh per (cell, material)"*.

- **Cell size 128 m**, axis-aligned grid over the map bounds. Rationale: at a driving camera's
  ~250 m useful view distance and a 70° FOV, a 128 m grid gives ~6–12 visible cells; smaller
  cells multiply draw calls, larger cells stop culling anything. Validate against the real
  camera path in P0 before committing to the number — this is the one tunable that changes
  the answer most.
- Emit each cell as its own node with a tight bounding volume so the loader's frustum cull is
  effective; use `partition()` to give each cell its own buffer so cells can stream (W6).
- **Roads are the exception**: a corridor crossing 8 cells must be split at cell boundaries or
  it defeats the partition. Split on the cell grid in `roadmerge.py` / the export step, not at
  runtime.
- Terrain: the 182 k-tri single primitive must be split to the same grid.

**Expected:** 3–10× reduction in submitted geometry depending on camera position, and — more
importantly — it makes cost proportional to *what you can see* instead of to map size. Without
this, every map size increase is a linear FPS regression.

### W3 — Texture memory: KTX2/Basis + atlas (fixes R2, the Blender path's killer)

1. **KTX2 supercompression is mandatory, not optional.** `textures_manifest.json` already
   specifies the codec policy per texture (`ETC1S (sRGB)` for albedo, `UASTC (linear, RG)` for
   normals) — the manifest exists, the encoder step does not. `tools/bake-glb.mjs` says so in
   its own header: *"KTX2/Basis texture compression needs the native `toktx` binary and is
   applied by the downstream bake service"*. **Build that step.** Use `textureCompress()` with
   `ktx2` or shell out to `toktx`.
   - ETC1S ≈ 0.5 bytes/px, UASTC ≈ 1 byte/px, both **stay compressed on the GPU**.
   - ~70 materials × 3 maps drops from ~1.1 GB to **~60–100 MB**. That is the R2 fix, whole.
   - **Exception:** alpha-tested foliage must not use ETC1S (its alpha slice is too coarse and
     grass dissolves). Use UASTC for anything with `alphaMode: MASK`. See the fidelity plan.
2. **Cap resolution by role, not by texel density.** `resolution_for()` currently derives
   resolution purely from tile span × px/m, so a facade lands at 2048². Add a per-role ceiling:
   facades/roads 1024, props/trim 512, decals/signage 256. At 60 km/h nobody resolves 320 px/m.
3. **Atlas the trim-sheet families.** `textures_manifest.json` already declares the intent
   (*"Facade tiles pack into a trim-sheet atlas at bake"*). Packing facade/roof/shopfront
   families into 2–3 atlases collapses the remaining material count and lets W1's `join()`
   merge across building types.
4. **Ship a texture LOD ladder.** KTX2 mip levels let you load mip 2 first and stream up.
   `textures_manifest.json`'s `perTileBudgetMB: {lod0: 24, lod1: 8, lod2: 2}` already defines it.

### W4 — Geometry LOD (fixes R4)

- **LOD0** ≤ 250 m: full geometry.
- **LOD1** 250–700 m: `simplify({ ratio: 0.4, error: 0.005 })` (meshopt) — drops window
  reveals, curb fillets, bevels. The 3 mm edge bevel from `build.add_edge_bevel` is invisible
  past ~30 m and is applied via modifier with `export_apply=True`, so it inflates triangle
  counts across the *whole* city; strip it from LOD1+ at source.
- **LOD2** > 700 m: per-cell merged shell — building silhouettes only, flat-shaded from the
  palette texture, no normal maps, roads as flat ribbons. Reuse the `citymap_minimap.glb`
  generator, which already produces exactly this (8 474 tris for the whole city).
- Emit LOD as sibling nodes per cell + a runtime switch on cell-centre distance. Do **not**
  use `MSFT_lod` — support is thin; a naming convention (`cell_12_lod1`) plus 20 lines of
  runtime code is more portable.
- Foliage gets a third rung: cards → single billboard → nothing (W7).

### W5 — Instancing (fixes R5)

- In the Blender add-on, build props/trees/lamps/signs as **linked duplicates or collection
  instances** sharing one mesh datablock, then export with glTF's gpu-instancing option so
  they land as `EXT_mesh_gpu_instancing`. `PLAN.md` already specifies this design (line 149) —
  it is the implementation that diverged.
- As a fallback that needs no add-on change: `instance()` from `@gltf-transform/functions`
  detects duplicate meshes post-hoc and rewrites them as instanced nodes. Cheaper to ship,
  catches less (it only finds *exact* mesh duplicates, and the merge-on-build has already
  destroyed most of them — which is why the producer-side fix is the real one).
- Per-instance variation (tint, scale, rotation) rides in the instance attributes, not in a
  new material — otherwise you have re-created R1.
- Runtime: `InstancedMesh` per (kind, cell) so instancing and culling compose. The browser app
  already does this in `src/procgen/props.ts` and `src/procgen/vegetation.ts`; the *export* is
  what flattens it. Fixing the export means the game inherits work already done.

### W6 — Mesh bytes and load (fixes R6)

- `quantize()` — POSITION to 14-bit, NORMAL/TEXCOORD to 8–10-bit. Alone, ~2× off 53 MB.
- `draco()` **or** `meshopt()`. Prefer **meshopt** here: comparable ratio, ~10× faster decode,
  and decode cost is a load-time stall you are already fighting (W8). Draco is already wired
  in `tools/bake-glb.mjs`; adding the meshopt path is small.
- Combined with `weld()` from W1, expect **59 MB → 6–10 MB**.
- `partition()` per cell (W2) so the first drivable cells stream first and the rest arrive
  behind the player. Order streaming by distance along the spawn road from
  `citymap_spawn.json`, which already gives you the spawn point and heading.

### W7 — Foliage fill rate (fixes R7)

The one place you may be genuinely GPU-bound. A driving camera sits ~1.5 m up and looks
*along* the ground, so grass cards are viewed at a grazing angle where each pixel is covered
by many cards, and `alphaMode: MASK` disables early-Z rejection so every one of them shades.

- Distance-band grass: cards ≤ 30 m, single crossed billboard 30–80 m, ground-texture tint
  only beyond. Bands must cross-fade by density, not pop.
- Cap the alpha-tested draw budget at 120 and *count* it — see the budget table.
- Sort alpha-tested foliage front-to-back per cell to recover some early-Z.
- Convert the 7 `BLEND` materials measured in the bundle to `MASK` or `OPAQUE`. `BLEND`
  disables depth write, so those 7 materials can draw *through* buildings — a correctness bug
  and a fill-rate bug at once.
- `vegetation.py` builds 2 faces / 8 verts per tuft merged into one mesh; once W2 splits by
  cell and W5 instances the tuft, both the byte cost and the culling problem go away together.

### W8 — Physics, semantics, and the load-time stall (fixes R8)

- **Colliders per cell, streamed** — build Rapier colliders for cells within ~300 m, drop them
  behind. 575 k resident trimesh triangles is both a memory and a broadphase-build cost.
- **Terrain as a heightfield, not a trimesh.** Rapier's heightfield collider is dramatically
  cheaper for the ground plane and the terrain is already a regular grid.
- **Convex decomposition for props.** A bus stop does not need a trimesh.
- Fix the 32 measured *"solid collider(s) intrude into a driving lane"* and 12 *"junction
  seam(s) step more than 8 cm (worst 639 cm)"* — a 6.4 m step launches the car, and players
  read that as "the physics is broken", which no frame rate fixes.
- **Move `city_semantics.json` parse off the main thread** (Worker + `structuredClone`, or
  split per cell). 5.5 MB of JSON is a ~100–300 ms blocking parse.
- Chunk GLB→scene conversion so no single task exceeds 50 ms; a 2-second freeze at load is
  the first thing a player judges.

### W9 — The budget gate (keeps R1–R8 fixed)

Extend `glbaudit.py`, which already computes almost everything needed (prims, materials,
images, tris, verts, extensions, image bytes) and already has the right failure philosophy:
*"a bad export is reported in Blender, not discovered in-engine a day later"*.

- Add rules: `draw_calls > budget`, `materials > 40`, `estimated_texture_vram > 192 MB`,
  `missing KTX2`, `missing mesh compression`, `unwelded ratio > 1.2`, `no LOD levels present`,
  `no spatial partition`. Reuse the existing `FAIL`/`WARN` levels and `--strict` exit code.
- Wire into `.forgejo/workflows` on a fixed offline fixture so a regression fails the PR.
- Add a **runtime** counterpart: an in-game overlay reporting draw calls, triangles, texture
  MB, p50/p99 frame time, and the LOD/cell counts, driven by
  `renderer.info` + `performance.now()`. You cannot hold a budget you cannot see while driving.

---

## 4. Development phases

Each phase is independently shippable and ends with a number, not a feeling. Sessions are
rough; the gates are not.

### P0 — Instrument and baseline · ~0.5 session · **blocking**

Nothing gets optimized until the baseline exists, and it must be *your* file, not mine.

- [ ] Run `python experiment-blender-plugin/citybuilder_osm/glbaudit.py <your-export>.glb --json`
      and commit the output as `docs/baselines/<date>-blender-export.json`.
- [ ] Same for the collision/surface/minimap GLBs.
- [ ] Add the runtime overlay from W9 (draw calls, tris, texture MB, p50/p99 frame time).
- [ ] Record a **fixed 60-second camera path** (spawn → 3 junctions → a park → back) as the
      single benchmark every later phase re-runs. Store it as JSON next to the baseline.
- [ ] Capture a Chrome performance profile on that path and classify: CPU-bound on draw
      submission, GPU-bound on fill, or stalling on memory. **This decides P1's variant.**
- [ ] Note the game's engine/loader and whether it registers `KHR_texture_transform`,
      `KHR_texture_basisu` and `EXT_meshopt_compression` (see §6 — this is the one thing I
      could not determine from this repo).

**Exit:** a committed baseline JSON, a reproducible camera path, and one sentence naming the
bottleneck. **Gate:** if the profile says GPU-fill-bound rather than draw-bound, reorder P1
and P4 — do not run the plan on autopilot.

### P1 — Post-process bake · ~1.5 sessions · **the big one**

Zero producer changes. Pure post-processing of the GLB you already have, extending
`tools/bake-glb.mjs`. This is where the FPS comes back.

- [ ] Write the `flattenTextureTransform()` gltf-transform function (W1.1).
- [ ] Chain: flatten → `dedup` → `palette` → `weld` → `join` → `prune` → `quantize` → `meshopt`.
- [ ] Build the KTX2 encode step against `textures_manifest.json`'s existing codec policy
      (W3.1), with the UASTC-for-`MASK` exception.
- [ ] Add per-role resolution ceilings (W3.2).
- [ ] Re-run the P0 camera path after each step and record the delta per step — you need to
      know which step bought what, because one of them will regress fidelity and you will need
      to find it fast.

**Exit / gate:**
- draw calls **4 702 → < 600**
- materials **2 382 → < 40**
- `city_scene.glb` **59 MB → < 10 MB**
- texture VRAM **< 192 MB**
- p50 frame time **< 16.6 ms** on the camera path
- **no visual regression** vs. the P0 screenshots — verified by the fidelity plan's R0 checks

> Honest expectation: P1 alone plausibly gets you from 20 to 55–60 FPS on the machine you
> tested. P2–P5 are what stop it falling back to 20 as the city grows, shadows come on, and
> props get populated.

### P2 — Spatial partition + streaming · ~2 sessions

- [ ] Producer-side 128 m cell grid; roads and terrain split on the grid (W2).
- [ ] `partition()` per cell; per-cell bounds in the node hierarchy.
- [ ] Runtime: distance-ordered cell streaming from the spawn point, with a hard "drivable
      radius is resident" invariant so the car never outruns the loader.
- [ ] Re-tune cell size against the P0 path (test 64 / 128 / 256 m and keep the numbers).

**Exit:** submitted draw calls and triangles now scale with *view distance*, not map size —
prove it by building a 4× larger area and showing p50 frame time flat within 10 %.

### P3 — LOD ladder · ~1.5 sessions

- [ ] LOD1 via `simplify()`; strip the 3 mm edge bevel from LOD1+ (W4).
- [ ] LOD2 merged shells, reusing the minimap generator.
- [ ] Runtime distance switch with hysteresis (switch bands must differ by ~15 % to stop
      LOD popping when the car sits at a boundary).
- [ ] Foliage distance bands (W7).

**Exit:** full-city view (worst-case camera, e.g. on a bridge) inside budget; no visible pop
on the camera path at 60 km/h.

### P4 — Instancing at source · ~1.5 sessions

- [ ] Blender add-on: props/trees/lamps/signs as shared mesh datablocks, exported as
      `EXT_mesh_gpu_instancing` (W5).
- [ ] Per-instance tint/scale as instance attributes, not new materials.
- [ ] Runtime `InstancedMesh` per (kind, cell).
- [ ] Replace `PLAN.md` §7 Tier 3's *"one merged mesh per material family (hold the line)"*
      rule with the cell-based rule, and say why in the doc — otherwise it gets re-broken.

**Exit:** props/vegetation cost is flat in *instance count* — 10× the trees for < 20 % frame
cost. Enables Tier 2 population (parked cars, roof clutter) without a perf cliff.

### P5 — Physics, load, and hitches · ~1.5 sessions

- [ ] Per-cell streamed colliders; terrain heightfield; convex props (W8).
- [ ] Semantics JSON off the main thread or split per cell.
- [ ] Chunked scene build, no task > 50 ms.
- [ ] Fix the 32 lane-intruding colliders and the 639 cm junction seam.

**Exit:** time-to-drivable < 3 s on a warm cache; p99/p50 frame time ≤ 1.4; zero frame > 50 ms
after the first second of play.

### P6 — Gate it · ~0.5 session

- [ ] `glbaudit.py` budget rules + `--strict` in `.forgejo/workflows` on a fixed fixture (W9).
- [ ] Runtime overlay promoted to a permanent debug key.
- [ ] Commit the final baseline next to the P0 one so the delta is in git forever.

**Exit:** a bundle that misses budget cannot merge.

### Suggested schedule

```
P0 ──► P1 ──► P2 ──► P3 ──► P4 ──► P5 ──► P6
0.5    1.5    2.0    1.5    1.5    1.5    0.5     ≈ 9 sessions
       ▲
       └── ship here and re-measure before committing to the rest
```

Run the fidelity plan's **R0/R1 in parallel with P1** — they touch the same bake step, and
"the city is fast now but the buildings are grey" is not a shippable milestone.

---

## 5. Where the changes land

| Area | Files | Phase |
|---|---|---|
| Post-process bake | `tools/bake-glb.mjs` (extend), new `tools/flatten-tex-transform.mjs` | P1 |
| KTX2 encode | new `tools/ktx2-encode.mjs`, reads `textures_manifest.json` | P1 |
| Bake resolution ceilings | `experiment-blender-plugin/citybuilder_osm/bakelib.py` (`resolution_for`, `TILES`) | P1 |
| Cell grid / partition | `citybuilder_osm/build.py`, `roadmerge.py`, `terrain.py`; `src/export/bundle.ts` | P2 |
| LOD generation | `citybuilder_osm/build.py`, new `lod.py`; minimap generator reuse | P3 |
| Instancing | `citybuilder_osm/props_gen.py`, `vegetation.py`, `export_game.py` | P4 |
| Colliders | `src/physics/`, `citybuilder_osm/export_game.py` | P5 |
| Audit + gate | `citybuilder_osm/glbaudit.py`, `.forgejo/workflows/` | P6 |
| Runtime (game side) | Dart Racer repo — outside this repository | P0/P2/P3/P5 |

Note that the browser app and the API share the pipeline
(`src/headless/generate.ts` mirrors `src/app/buildCity.ts`, both export through
`src/export/bundle.ts`), so a fix in the bake step lands on all three surfaces at once. The
Blender add-on is a separate implementation and needs its own change for anything
producer-side (P2–P4).

---

## 6. Open questions — needed from the game side

I could not answer these from this repository, and two of them change the plan:

1. **Engine and loader.** three.js? Babylon? Custom WebGL2/WebGPU? This determines whether
   `KHR_texture_transform`, `KHR_texture_basisu` and `EXT_meshopt_compression` are honoured or
   silently dropped — and a dropped texture transform is, by itself, a plausible explanation
   for "building textures not rendering well" (see the fidelity plan, cause C1).
2. **Shadows.** On? One directional light with one shadow map across 1.5 km gives ~0.5 m per
   texel *and* doubles draw submission. If shadows are on, cascaded shadow maps with a 120 m
   near cascade may outrank several workstreams here.
3. **Post-processing.** `@react-three/postprocessing` is a dependency of the editor. If the
   game runs bloom/SSAO/SMAA at 1080p on integrated graphics, that is 4–8 ms before anything
   is drawn.
4. **Target hardware and resolution.** "60 FPS on a 2019 laptop at 1080p" and "60 FPS on a
   mid-range phone" are different plans; the mobile column in §2 is a guess until you confirm.
5. **Which export produced the 20 FPS file** — Blender add-on version and the
   `texture_detail` / `draco` / `vertex_colors` settings you used. `MED` vs `HIGH` is a 2×
   texture-byte difference before any of this work.
6. **Map area.** The 20 FPS measurement's bbox size, so the budgets can be normalized per km².

---

## 7. Risks

| Risk | Mitigation |
|---|---|
| Flattening `KHR_texture_transform` breaks any material that shares an atlas | Do it *before* atlasing (W3.3), and assert in `glbaudit` that no flattened material has UVs outside the wrap mode it declares |
| `join()` per cell still leaves too many draws because material count stays high | W1 steps 1–3 must land *before* W1.5; measure material count after `dedup`, and if it is > 40, atlas (W3.3) before joining |
| `simplify()` wrecks facades (window grids are exactly what mesh simplifiers destroy) | LOD1 starts at 250 m; verify with A/B screenshots at the band boundary, and exclude shopfront geometry from simplification |
| KTX2/ETC1S destroys alpha-tested foliage | UASTC for every `MASK` material — already an explicit exception in W3.1 |
| Cell splitting reintroduces the seam/flicker defects `PLAN.md` §Phase 8 is fighting | Split on cell boundaries *after* the surface-authority work, or accept cuts only in road-interior geometry; re-run `test_flicker.py` and the ray-cast surface audit as a gate |
| Streaming pops in while driving | Prefetch along the spawn heading and the current velocity vector; keep a 2-cell margin resident |
| Optimizing the wrong bottleneck because the baseline was mine, not yours | P0 is blocking and gates P1's ordering |
| Perf work regresses the photoreal track (`PLAN.md` §7) | Keep the A/B camera renders from `test_offline_scene.py` as the visual gate on every phase |

---

## 8. What I would do first if I had one afternoon

1. Run the audit on your file (10 min) — you may find the Blender path is *worse* than 4 700
   draws, or that it is fine on draws and purely VRAM-bound. It changes the order.
2. Turn on `draco` in the export dialog and run `npm run bake` (5 min) — free, already built,
   tells you how much of the problem is bytes.
3. Set `texture_detail` to `LOW` and re-export (15 min). If FPS jumps, R2 is confirmed and W3
   is your whole first sprint. If it does not move, R1/R3 own the problem and P1's material
   collapse is the whole first sprint.

That is three hours to know which half of this document you actually need.

---

## 10. Implementation log

Measured on the Prague sample (`export/star-m-sto-prague/`), a ~2.9 × 2.8 km area.
Reproduce with:

```bash
npm run generate -- --sample prague          # producer-side fixes
npm run bake -- export/star-m-sto-prague/*.glb --out baked/   # post-process (P1)
npm run audit:glb -- baked/city_scene.glb    # the §2 gate
npm run bake -- <scene>.glb --sweep          # re-tune the cell size
```

### 10.1 Headline result

| Metric | Baseline | Producer fix | + post-process bake | Budget |
|---|---:|---:|---:|---:|
| **Draw calls visible @ 250 m** | **1 252** | 354 | **303** | ≤ 400 ✅ |
| Draw calls in file | 4 702 | 2 031 | 1 802 | — |
| **Unique materials** | **2 382** | 89 | **63** | ≤ 40 ⚠️ |
| Triangles (file) | 821 325 | 821 704 | 821 704 | — |
| Vertices | 1 698 277 | 1 315 690 | 1 020 823 | — |
| Verts / triangle | 2.07 | 1.60 | 1.24 | ≤ 1.5 ✅ |
| `city_scene.glb` | 59.1 MB | 56.5 MB | **16.6 MB** | ≤ 12 MB ⚠️ |
| `city_collision.glb` | 18.1 MB | 17.3 MB | **1.85 MB** | — |
| Whole bundle | ~83 MB | ~78 MB | **17.8 MB** | ≤ 35 MB ✅ |
| Texture VRAM | ~32 MB | ~32 MB | ~31 MB | ≤ 192 MB ✅ |

**Draw-call submission is 4.1× lower and the bundle is 4.0× smaller.** Every `FAIL`
from the §2 gate is cleared; three `WARN`s remain (see §10.5).

### 10.2 What the diagnosis got right, and what it missed

Right: the scene was CPU-bound on draw submission, not on triangles or pixels, and
the per-object texture transform was the keystone.

**Missed:** §1.1 attributed the draw calls to the texture transform alone. Measuring
the primitive histogram showed the larger cause — **2 324 of 2 378 meshes were
two-slot buildings** (wall + roof) that `optimizeSceneForExport` passed through
untouched, accounting for **4 648 of the 4 702 draw calls**. The transform explained
the *material* count; multi-material passthrough explained the *draw calls*. Both had
to be fixed, and the second was not in the original plan.

### 10.3 Shipped — producer side (browser + World API + CLI share this path)

- **`src/export/optimizeScene.ts`**
  - Bakes each material's texture `repeat`/`offset` into the geometry's `uv`
    attribute and drops it from the material signature (§W1). Refuses, per material,
    when it would change the render (rotation, clamped wrap with a non-identity
    transform, slots disagreeing) and *counts the reasons* so the residue is a lead
    rather than a mystery.
  - **Splits multi-material meshes by geometry group** into one single-material
    piece per slot, compacted to only the vertices it references. This is what
    unlocked the draw-call win — and it is also the fix for fidelity cause C3, since
    every piece is now slot 0 of its own mesh.
  - Merges per **(spatial cell, material)** instead of city-wide (§W2), so batches
    stay frustum-cullable. Cells are assigned per *source object*, never per split
    piece — a unit cube's faces have bbox centres at ±0.5 and would otherwise
    fragment one small building across three cells.
  - Reports `cells`, `unbakeableTransforms`, `unbakeableReasons`,
    `multiMaterialSplit`, `multiMaterialPassthrough`.
- **`src/materials/library.ts`** — two register bugs found *because* the optimizer
  refused to bake their transforms (both are also fidelity C2):
  - `roadMaterial()` applied the per-segment UV jitter to `map` and `normalMap` only,
    leaving `roughnessMap`/`metalnessMap` at offset 0 — the roughness pattern slid
    out of register with its own albedo. Now every attached map takes the offset.
  - The road and sidewalk repeat loops set only `map` and `normalMap`, leaving the
    shared `mr` texture at repeat 1 — **a 1 m period against the albedo's 6 m, so
    roughness detail tiled six times too fast on every road in the city** (2.4× on
    sidewalks). Invisible in a still, a crawling shimmer under a moving sun.
  - Together these two took `slot-mismatch` refusals from 994 to **0**, which is what
    dropped materials from 1 050 to **89** — the theoretical minimum (89 distinct
    looks).
- **`src/procgen/buildings.ts`** — the pitched-roof fan built `position`-only
  geometry and was assigned a *textured* roof material, so **182 roof primitives had
  no `TEXCOORD_0` and could not sample their texture at all**: every gabled, hipped,
  pyramidal, mansard and skillion roof in the city fell back to its white
  `baseColorFactor` and rendered as a flat untextured slab. Now carries planar-XZ
  UVs in metres, matching the pipeline convention. Found by the new gate rule F3.
- **`tools/generate-city.ts`** — prints the optimizer's numbers and writes them to
  `manifest.json` under `optimizer`, so a regression is visible in the artifact.

### 10.4 Shipped — post-process bake (P1) and the gate (P6)

- **`tools/glb/flattenTextureTransform.mjs`** — the §W1.1 keystone as a
  gltf-transform transform, for bundles produced elsewhere (notably the Blender
  add-on). On the *unfixed* baseline it baked 2 340 material transforms into 4 656 UV
  accessors and took materials 2 382 → 61 in one step. Identity transforms are
  stripped rather than left in place, since a material declaring `scale [1,1]` will
  not dedup against one declaring nothing.
- **`tools/glb/joinByCell.mjs`** — merge per (cell, material) with the node graph
  intact. Refuses to merge nodes carrying `extras` by default, because the collider
  GLB's per-node physics semantics are load-bearing; for the visual scene it merges
  and **aggregates the `{objectId}` provenance onto the batch as `mergedFrom`** (4 262
  ids preserved on the baseline) rather than dropping it.
- **`tools/glb/stats.mjs`** — budget accounting in the same vocabulary as the Python
  gate. Its central metric is **worst-case visible draw calls**, not the file total:
  once geometry is cell-partitioned the file holds cells the camera can never see at
  once, so gating on the file total would punish the very fix being applied.
- **`tools/bake-glb.mjs`** — the full chain
  (flatten → dedup → palette → weld → joinByCell → prune → quantize → meshopt/draco),
  per-step stats, `--sweep`, `--strict`, `--json`, and `--no-<step>` for bisecting a
  fidelity regression to the step that caused it.
- **`tools/ktx2-encode.mjs`** — the §W3 encoder. **Complete but gated on the native
  `toktx` binary, which is not installed here, so the encode path is unexercised.**
  `--check` reports the full plan and works today. Its codec policy encodes the two
  load-bearing rules: data channels (normal/ORM/occlusion) get UASTC because ETC1S
  ringing reads as roughness banding, and **anything with `alphaMode: MASK` gets
  UASTC, never ETC1S** — ETC1S's coarse alpha slice dissolves a grass-blade mask
  (fidelity C10). Verified on the sample: it correctly routes the one MASK texture
  and all 21 data channels to UASTC.
- **`citybuilder_osm/glbaudit.py`** — budget rules B1–B9 plus fidelity rules F5
  (one-sided MASK), F6 (slots disagreeing on texture transform), W5 (BLEND), W6
  (texture-transform dependency). Added a pure-stdlib PNG/JPEG/KTX2 header reader so
  the **VRAM** rule can fire at all (pixel count is what decides VRAM and a GLB never
  states it), and a scene-graph walk that computes the *same* visible-draw-call metric
  as the JS tool — the two gates agree to the unit on the sample (1 252 → 303).
- **`citybuilder_osm/bakelib.py`** — per-role resolution ceilings (§W3.2) so a facade
  tile stops landing at 2048² (~320 px/m), with VRAM accounting in
  `textures_manifest.json`. The self-test asserts no ceiling starves a surface below
  120 px/m — a guard that immediately caught a first attempt where a 256 px decal
  ceiling left the 3 × 3 m `road_patch` at 85 px/m, on the road, which is the product.
- **`citybuilder_osm/export_game.py`** — reports resident texture VRAM in Blender at
  export time and warns past 192 MB, so the Blender path's dominant cost stops being
  invisible until someone loads the file in a browser.
- **`tools/run-selftests.mjs`** + CI — the add-on's seven bpy-free module self-tests
  had no collective runner; now `npm run test:selftests` runs them and CI calls it,
  followed by `glbaudit --strict` on every `export/*/city_scene.glb`.

### 10.5 Remaining WARNs, and why they are not FAILs

| Code | Value | Why it stands |
|---|---|---|
| B2 | 63 materials vs 40 | 63 distinct looks for a whole city (asphalt variants, facades, roofs, glass, foliage, water, props) is near-minimal. The budget's *purpose* — draw-call pressure — is met at 303 visible draws, so this is a WARN. Atlasing (§W3.3) is the way to actually reach 40, and it is P3 work. |
| B5 | 16.6 MB vs 12 MB | KTX2 is the missing 4.6 MB. Blocked on `toktx`. |
| B7 | no KTX2 | Same. Install KTX-Software and run `npm run bake:ktx2`. |

### 10.6 Bugs found by the tooling while building it

Worth recording because each was invisible before there was a number for it:

1. Roughness/metalness maps tiling 6× too fast on every road (producer, C2).
2. Per-segment UV jitter desynchronising roughness from albedo (producer, C2).
3. 182 pitched-roof primitives rendering untextured white (producer, F3).
4. `getSize()` throwing on a malformed image and taking down the whole bake report.
5. An identity texture transform left in place, silently blocking material dedup.
6. My own F3 rule firing on untextured geometry that renders exactly as intended.
7. My own B8 threshold (1.2 verts/tri) unreachable for hard-edged architecture,
   whose welded floor is 1.24 — raised to 1.5 with the reasoning recorded.
8. My own cell assignment fragmenting single objects across cells at boundaries.

### 10.7 Still outstanding

- **P0** — the baseline on *your* Blender export, the runtime overlay, and the fixed
  camera path. Everything above is producer-side and measured on the browser export;
  **no in-game FPS has been measured**, because the game is a separate repository.
- **W3 encode** — needs `toktx` installed. This is the whole fix for the Blender
  path's ~1.1 GB VRAM, and it is one binary away.
- **P2 streaming** — cells and per-cell naming exist; the runtime streamer, the
  drivable-radius-resident invariant, and `partition()` per cell do not.
- **P3 LOD**, **P4 instancing at source**, **P5 physics/load hitches** — untouched.
- **W7 foliage fill rate** and the 7 `BLEND` materials — untouched (the audit reports
  them; nothing converts them yet).
