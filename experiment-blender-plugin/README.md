# CityBuilder OSM — Blender add-on (v0.9.8)

Build a game-ready 3D city in Blender from OpenStreetMap: **framed roads** (curbs,
sidewalks, grass verges, lane markings, crosswalks, junction pads), **elevation**
(corridor solve + flat/hills/real-DEM terrain), **buildings v2** (courtyard holes, gabled/
hipped/pyramidal roofs, procedural facade shaders with lit windows), **landmark bridges**
(suspension + stone arch), **street props** (lamps, signals, signs), and **one-click game
export** (`unity_city.json` + `city_scene.glb`, matching the CityBuilder app contract).

Docs: [PLAN.md](PLAN.md) (roadmap) · [SPEC.md](SPEC.md) (module contracts) ·
[specs/](specs/) (engineering specs ported from the app).

```
citybuilder_osm/            add-on source (Blender extension, pure stdlib)
citybuilder_osm-0.9.8.zip   ready-to-install package (rebuild after ANY source edit)
test_headless.py            integration matrix (quick | prague | goldengate)
test_bake.py                export contract test — no white materials, ever
test_matlib.py/test_export.py  Blender-side module tests
showcase.py                 Cycles beauty renders from a saved .blend
tools/inspect_glb.py        audit any GLB (materials, UVs, textures, size)
```

## The export bakes textures — and it has to

Blender's glTF writer can only translate one material shape: an image or a
constant on a Principled BSDF socket. Every material this add-on builds is a
procedural node graph (Noise, Brick, ColorRamp, Mix, Attribute), which is
outside that subset — and the exporter does not warn, it silently drops the
link and writes the socket default. For Base Color that default is **white**.

Measured on a Prague build before v0.9.5: **37 of 67 materials exported as
untextured white**, and the 30 that survived did so only because the exporter
reached past the graph to the raw ambientCG image, discarding the AO, tint,
wear, macro variation and wetness layered on top. That is why a v0.9.4 export
loaded in-engine as a smooth, well-shaped, entirely white city.

v0.9.5 bakes instead. *Export Game Bundle* now:

1. **Guarantees UVs** — box-projects metre-scale UVs onto any mesh that has
   none (six prop meshes had none, so any texture on them sampled one texel).
2. **Bakes every material** to `basecolor` / `orm` / `normal` / `emissive`
   images via Cycles, then rebuilds it as a Principled BSDF fed directly by
   those images. Baked as a **tile in metres** — all UVs here are metres, so
   one tile reproduces the surface anywhere at true physical scale, and the
   sampler transform is `1/tile` (`KHR_texture_transform`). Constant materials
   stay constant, with no texture at all.
   Resolution is **derived per material from a texel-density target**, not
   fixed — see below.
3. **Carries per-face variation as `COLOR_0`** — facade palette, foliage
   lush/dry, an ~80 m anti-tiling field, and wheel-path wear on the asphalt.
   Every glTF consumer multiplies COLOR_0 into base colour for free.
4. **Audits the result** and reports failures in Blender, so a broken export is
   caught here rather than in-engine a day later.

Bakes are cached on disk per material, resolution and look, so the first export
of a look costs ~1-3 min and later ones are near-instant. Tick *Force rebake*
after editing `matlib.py`.

### Sharpness is a density target, not a resolution

v0.9.5 baked every material at a fixed 512 px. That makes sharpness depend on
how large a tile happens to be, and the result was visibly blurry grass,
terrain and asphalt in-engine while small props stayed crisp:

| material | tile | v0.9.5 | v0.9.6 | v0.9.7 |
|---|---|---|---|---|
| terrain | 12 m → 8 m | 43 px/m | 256 px/m | **128 px/m** |
| facades | 12.8 m → 6.4 m | 40 px/m | 320 px/m | **160 px/m** |
| asphalt / kerb / markings | 8 m → 4 m | 64 px/m | 256 px/m | **256 px/m** |
| grass / forest floor / sand | 6 m → 3 m | 85 px/m | 341 px/m | **341 px/m** |
| storefront | 5.2 m → 3.2 m | 98 px/m | 320 px/m | **320 px/m** |

*Texture detail* in the export dialog sets **texels per metre of real surface**
(Low 128 / Medium 256 / High 384) and each material's resolution is derived from
that and its tile, rounded to the nearest power of two. Two tile spans were
halved as part of the same budget — a facade's window grid and a grass tile are
openly periodic, and their large-scale break-up comes from the `COLOR_0` macro
field rather than from an enormous tile, so halving the repeat buys 2x the
density for the same bytes.

### v0.9.7: density alone is not a budget — VRAM is

A texels-per-metre target says how sharp a surface should be. It says nothing
about what the result costs, and **PNG/JPEG decompress to full RGBA on the GPU**,
so the file size hides the real number completely:

| Texture detail | resident VRAM, v0.9.6 | v0.9.7 (role ceilings) | v0.9.7 + KTX2 |
|---|---:|---:|---:|
| Low — 128 px/m | 203 MB | 203 MB | **51 MB** |
| **Medium — 256 px/m** | **813 MB** | **460 MB** | **115 MB** |
| High — 384 px/m | 1665 MB | 570 MB | **143 MB** |

*(46 baked materials × 3 maps, full mip chains. Desktop budget is ~192 MB; mobile
is 96 MB.)*

A Medium export used to reside as **~813 MB** while shipping a ~60 MB file. That
is a browser thrashing at 20 FPS with nothing in the export log to explain it —
the geometry is fine, the materials are fine, and the camera direction makes no
difference.

v0.9.7 adds a **per-role resolution ceiling** on top of the density target
(`bakelib.ROLE_CEILINGS`): road/facade/ground 1024, props 512, decals 512. The
5.2 × 6.4 m facade tile no longer lands at 2048 px (≈320 px/m — nothing resolves
that at 60 km/h), which is where the terrain and facade rows above lose half
their density. A self-test asserts no ceiling starves any surface below
**120 px/m**; it caught a first attempt where a 256 px decal ceiling left the
3 × 3 m road patch at 85 px/m, on the road, which is the product.

**Ceilings alone are not enough — they buy 1.8×, and Medium is still 2.4× over
budget at 460 MB.** The actual fix is KTX2/Basis supercompression, which stays
compressed on the GPU (~1 B/px instead of 4) and brings Medium to **115 MB**,
inside budget. `textures_manifest.json` already records both numbers per export:

```json
"vram": { "residentMB": 460.1, "residentMBIfKtx2": 115.0, "budgetMB": 192 }
```

Encoding needs the native `toktx` binary and runs from the repo root:

```sh
node tools/ktx2-encode.mjs <out>/city_scene.glb --manifest <out>/textures_manifest.json --check
node tools/ktx2-encode.mjs <out>/city_scene.glb --manifest <out>/textures_manifest.json
```

`--check` prints the codec plan without encoding. The policy matters: normal and
ORM maps get **UASTC** (ETC1S ringing reads as roughness banding and visible
facets in a normal map), and anything with `alphaMode: MASK` gets UASTC too —
ETC1S stores alpha in a separate coarse slice and a thin grass-blade mask
dissolves into noise, which would make foliage look *worse* than uncompressed.

Until `toktx` is installed, **export at Low** for browser targets. The export
operator now reports resident VRAM and warns when it exceeds 192 MB, so this
stops being a surprise discovered in-engine.

### v0.9.7: the export is gated on a performance budget

`glbaudit` was already the gate against white materials and missing UVs. It now
also enforces the runtime budget from
[docs/dart-racer-optimization-plan.md](../docs/dart-racer-optimization-plan.md) §2,
and reports findings in Blender the moment the export finishes:

| Rule | What it catches |
|---|---|
| **B1** | draw calls over budget — measured as what a camera can *see* in a worst-case 250 m view, not the file total, since cell-partitioned geometry puts most of the file outside any one frame |
| **B2** | too many unique materials. If images ≪ materials it names the cause: a per-object texture transform |
| **B3/B5/B8** | visible triangles, download size, unwelded geometry |
| **B4** | resident texture VRAM — the number above |
| **F5** | an `alphaMode: MASK` material that is not `doubleSided`: crossed foliage cards vanish from one side, which reads in-game as grass randomly missing as the camera turns |
| **F6** | a material whose texture slots disagree on `KHR_texture_transform`. Engines apply one transform per material, so the normal/ORM maps tile against the base colour |
| **F3** | a primitive using a *textured* material with no `TEXCOORD_0` — the texture cannot be sampled at all and the surface renders flat. This rule found 182 pitched-roof primitives rendering as untextured white slabs in the browser pipeline |
| **W5/W6** | `alphaMode: BLEND` (no depth write, sorts badly, draws through buildings); reliance on `KHR_texture_transform` at all |

Rules that only describe a lit textured scene are skipped for the collider,
surface and minimap GLBs, which are position-only unlit geometry by design.

Audit any GLB from the command line, with `--strict` for a non-zero exit:

```sh
python3 citybuilder_osm/glbaudit.py city_scene.glb --strict
```

Measured on Prague at Medium: **+1 MB of texture** (6.0 → 7.0 MB) for 4-8x the
texel density. `test_bake.py` asserts a 120 px/m floor across every material so
this cannot silently regress.

If a surface still reads soft in-engine after this, the remaining lever is on
the **engine** side, not here: ground planes viewed at grazing angles need
**anisotropic filtering** (glTF samplers cannot request it — it is a texture
import setting) and correctly generated mipmaps.

Verify any bundle yourself:

```sh
python3 tools/inspect_glb.py path/to/city_scene.glb        # human report
python3 tools/inspect_glb.py path/to/city_scene.glb --strict  # exit 1 on FAIL
```

### v0.9.8: lit windows survive the bake

Night windows were broken in the export by **two bugs that cancelled each other
out**, which is why neither was visible:

1. The emissive bake read the Emission **colour** socket only and threw away the
   node-driven **strength**, which is what masks the lit cells. Every texel of a
   facade emitted, so whole buildings glowed as one flat slab instead of showing
   a scatter of windows.
2. The lit-cell gate itself was a white-noise hash thresholded at `0.82`
   ("~18 % of cells lit"). That is correct for a Cycles render and impossible
   for a baked export: `bakelib` bakes the facade to a tile of **2 columns × 2
   floors**, so the exported city only ever samples **four** hash values — and
   they are the same four constants for every facade material in every city.
   None of the four clears 0.82. Fixing (1) alone therefore turned
   *every window lit* into **zero windows lit citywide**.

Both are fixed. The bake now writes normalised **radiance** (colour × strength),
handing the measured peak to `KHR_materials_emissive_strength` — glTF has no
strength map, so baking the product is the only way to carry a masked emitter
(`bakelib.emissive_plan`). And `matlib._lit_cell` lights **one deterministic
cell per 2 × 2 block** (25 %), on exactly the period the baked base colour
already repeats on, so the lit windows are no more regular than the window grid
they sit in. It cannot roll snake-eyes the way a four-sample hash can. Cycles
renders lose the old per-cell scatter; that is the price of one tile per
material.

`test_bake.py` pins both halves: any material that emits must have an
`emissiveTexture`, and that map must read as a **mask** (mostly dark) rather
than a lit rectangle — a constant emission on something wall-sized *is* the bug.

Grass and leaf cards are also painted at **256 px** (was 128), since baking a
card larger cannot invent detail the source art never had.

## Install / upgrade

> If an earlier version is already installed, installing the new zip over it upgrades in place
> (same extension id). Restart Blender afterwards.

1. Blender 4.2+ (tested on 5.1): https://www.blender.org/download/ or `brew install --cask blender`.
2. **Edit ▸ Preferences ▸ Get Extensions ▸ ˅ (top-right) ▸ Install from Disk…** → pick
   `citybuilder_osm-0.9.8.zip`.
3. **Preferences ▸ System ▸ Network → enable "Allow Online Access"** (OSM fetch; DEM
   terrain and photo textures also download on first use).

Photo-PBR textures (ambientCG, CC0 — game-legal) download once on the first build
(~50–90 MB) into the extension's user cache and are reused forever. Untick
*Photo textures* in the panel for fully-offline procedural builds.

## Use

1. 3D viewport → press **N** → **CityBuilder** tab.
2. Pick a **Location preset** (Prague, Golden Gate, Manhattan, London, Tokyo) or enter
   lat/lon (Google Maps right-click copies coordinates).
3. Choose **Terrain**: Flat / Gentle hills / Real elevation (AWS Terrain Tiles).
4. **Build City** — blocks 10–60 s depending on radius (progress in the cursor).
5. **See the materials: press Z → Material Preview** (Solid mode shows flat colors only).
   Best quality: switch render engine to Cycles and use Z → Rendered.
6. **Export for game**: the panel's *Export Game Bundle* writes `unity_city.json`,
   `citymap_spawn.json`, `city_scene.glb` and `textures_manifest.json` (glTF is Y-up;
   Unity X-flip handled like the app's exporter). Leave **Bake textures** ticked —
   see below; without it the GLB is white in every engine.

## Headless test matrix (CI-able)

```sh
blender --background --factory-startup --online-mode --python test_bake.py -- outdir
blender --background --factory-startup --online-mode --python test_headless.py -- quick outdir
blender --background --factory-startup --online-mode --python test_headless.py -- prague outdir
blender --background --factory-startup --online-mode --python test_headless.py -- goldengate outdir
# beauty renders from a saved matrix .blend:
blender --background outdir/prague.blend --python showcase.py -- outdir/prague_beauty [bridge]
```

Each scenario asserts geometry counts and renders an overview + a **driver-camera** shot.
Every pure module also self-tests: `cd citybuilder_osm && python3 <module>.py`.

## Rebuild the zip

Editing files under `citybuilder_osm/` does **not** change what Blender runs — Blender
loads its own copy under `…/extensions/user_default/citybuilder_osm`. Rebuild and
reinstall after every source change, then restart Blender:

```sh
blender --command extension build --source-dir citybuilder_osm \
        --output-filepath citybuilder_osm-0.9.8.zip
blender --command extension install-file --repo user_default --enable citybuilder_osm-0.9.8.zip
```

Keep the zip filename in step with `version` in `citybuilder_osm/blender_manifest.toml`,
and delete superseded zips so nobody installs a stale one.

## Attribution (ship with your game)

- Map data: **© OpenStreetMap contributors (ODbL 1.0)** — embedded in every export.
- DEM terrain: Terrain tiles by Mapzen/Tilezen via AWS Open Data; SRTM/3DEP courtesy USGS.

## Known limits (see PLAN.md roadmap)

- Hipped roofs are ridge approximations (bpypolyskel vendoring is v0.6); complex/concave
  footprints fall back to flat.
- Tree-lawn does not yet taper at junction mouths; tunnels are skipped, not rendered.
- UI blocks during fetch; radius capped at 1.5 km (tiled fetch is v0.6).
- Parallel-way merge (v0.6.1) absorbs cycle tracks/sidewalks and clamps dual
  carriageways to a shared median; roundabout-specific junction treatment and
  full lane-graph markings are still pending.
- **`COLOR_0` reaches only material slot 0 of a multi-material mesh.** Blender 5.2's
  glTF writer serialises real vertex-colour data for the first primitive of a mesh
  and a white array for the rest (verified against the evaluated depsgraph mesh —
  the data on the Blender side is correct). In practice the asphalt on `Roads` and
  all single-material meshes (verge grass, shrubs, terrain) do get their variation;
  facade palette variety on `building_wall` does not. The export reports how many
  slots were dropped. Fix is one of: split merged meshes per material for the
  export, or bake one material variant per palette entry.
- Baked tiles freeze 3D-noise materials into a repeating 2D tile; the `COLOR_0`
  macro field is what hides the repeat, so do not export with variation off.
  v0.9.6 halved several tile spans to buy texel density, so the repeat is
  tighter than before and the macro field matters more, not less.
- Grass and leaf cards are painted procedurally at 256 px (was 128). Baking
  them larger cannot invent detail the source art never had, so that number is
  the real ceiling on how sharp a grass tuft can be.
- Heavy Overpass boxes (giant park relations, e.g. Golden Gate/Presidio) can 504;
  the fetch degrades gracefully (relations dropped) but may still fail under
  mirror load — retry, shrink radius, or use the tiled fetch when it lands.
