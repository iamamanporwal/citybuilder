# Dart Racer render fidelity plan — why the textures don't come through

**Status:** **R1 partially implemented; five real defects found and fixed. R0, R2–R4
outstanding.** See [§8 Implementation log](#8-implementation-log). The triage table in
§2 now carries verdicts. The two newest (C16, C17) were found on the **Blender bake**
path and were not in the original triage: emission baked without its mask (whole
buildings glowed at night) and every tile bake covering only its first square metre.
**Scope:** the *"building textures and grass textures are not rendering well"* half of the
import problem — material transport, texture correctness, foliage, and shading.
**Companion doc:** [dart-racer-optimization-plan.md](dart-racer-optimization-plan.md) (FPS).
The two share Phase 0 and the same bake step; R0/R1 here run **in parallel with P1 there**.

---

## 1. The core idea: this is a transport problem, not an art problem

The city looks right in Blender and wrong in the game because a glTF is a **lossy contract**.
Blender's exporter and your engine's loader each support a *subset* of what the material
system can express, and the intersection is narrow. `bakelib.py` documents this better than I
could:

> *"Blender's glTF exporter can only translate a narrow material pattern: an Image Texture
> (optionally through UV Map / Mapping) wired straight into a Principled BSDF socket, plus
> constant factors. Everything CityBuilder's matlib builds — Noise, Brick, ColorRamp, Mix,
> Math, Attribute, White Noise — is outside that subset. The exporter does not fail on it; it
> silently drops the link and writes the socket's default, which for Base Color is white.
> [...] Measured on a Prague quick build before this module existed: 37 of 67 materials
> exported as untextured white."*

So the bake system already exists and already solves the biggest version of this problem.
What you are seeing now is the **next layer of the same class of failure**: things that survive
the exporter but are then dropped, mis-scaled, mis-decoded, or mis-filtered on the *loader*
side. Each is independently invisible in Blender and independently fixable.

There are exactly **seven links in the chain**, and a break in any one produces
"textures not rendering well":

```
matlib shader graph
  └─(1) bake to images ─────────── bakelib.bake_scene
      └─(2) rebuild as glTF-safe Principled twin ── bakelib.swap_materials
          └─(3) per-face variation as COLOR_0 ───── vertexcolor.write_colors
              └─(4) Blender glTF writer ─────────── export_scene.gltf
                  └─(5) post-process bake ───────── tools/bake-glb.mjs  (+ KTX2, planned)
                      └─(6) engine loader ────────── ??? ← least known, most suspect
                          └─(7) engine material/shader + sampler state
```

Links 1–4 are in this repo and testable offline. Link 5 is partly built. **Links 6–7 are in the
Dart Racer repo and I have no visibility into them** — which matters, because the two most
likely causes below live there.

---

## 2. Triage table — run this first

Each row is a candidate cause with a cheap, decisive test. Do not fix anything until you know
which rows are true; several of these produce *identical* symptoms and the fixes are unrelated.

> **Verdicts so far** (browser / API path only — see §8): **C1** dependency removed ·
> **C2 TRUE, fixed (two instances)** · **C3 TRUE, fixed** · **F3 TRUE, fixed (182 roof
> primitives)** · **C10** pre-empted · **C11 TRUE, 7 materials, not yet fixed** ·
> **C13** 52/63 materials still lack normal maps · **C4, C5, C6, C7, C8, C9, C12, C14,
> C15 unverified.** Nothing below has been checked against the Dart Racer engine, which
> is where C1/C2/C4/C6/C7/C15 ultimately live.

| # | Candidate cause | Symptom it produces | Decisive test | Where the fix lands |
|---|---|---|---|---|
| **C1** | Engine ignores/mishandles `KHR_texture_transform` | Facades and roads show **one enormous stretched texel**, or a tiny corner crop of the tile. Reads as "no texture" or "blurry mush" | `glbaudit.py <file>` — is `KHR_texture_transform` in `extensionsUsed`? Then confirm the loader honours it. Or: flatten the transform into UVs (opt. plan W1.1) and see if it fixes itself | Engine, **or** bake step (flatten) |
| **C2** | Engine applies only **one** texture transform per material | Base colour tiles correctly, **normal/roughness tile wrong** → surfaces read flat or weirdly scaled under a moving sun | Compare `KHR_texture_transform` blocks across a material's slots for differing scale | Bake step: force all slots to identical transforms, or flatten into UVs |
| **C3** | `COLOR_0` dropped on material slots > 0 | **Every building the same tint** — facade palette variety gone. This is the most likely "building textures not rendering well" | Already reported by your own exporter as a warning (`export_game.py`, the `slots_dropped_by_exporter` branch). Check the export log | Producer: split multi-material meshes, or bake tint into the atlas |
| **C4** | Engine ignores `COLOR_0` entirely, or double-applies it | All-flat tint (ignored), or **everything too dark** (multiplied twice with `baseColorFactor`) | Author a 2-material test GLB with a known red `COLOR_0` and load it | Engine material setup |
| **C5** | JPEG base colour above 512 px | Window grids show **ringing/blocking**; saturated facade paint shifts hue | `bakelib._JPEG_KINDS = {"baseColor", "emissive"}` — base colour is *always* JPEG. Re-export one material as PNG and A/B | `bakelib._fmt_for` |
| **C6** | Colour space wrong on load | Facades **washed out** (linear read as sRGB) or **muddy/dark** (sRGB read as linear) | Load a 50 % grey swatch; sample the framebuffer | Engine loader (`colorSpace` on the texture) |
| **C7** | No mipmaps / no anisotropic filtering | Roads and facades **shimmer and crawl** while driving — the single most "cheap looking" tell | Stand still: sharp. Drive: sizzles. Then it's filtering | Engine sampler state |
| **C8** | `alphaMode: MASK` + mipmapped alpha | **Grass thins out and disappears** with distance; foliage looks sparse/patchy | Walk the camera back from a verge and watch coverage fall | Bake step (alpha-coverage mips) + LOD |
| **C9** | Foliage cards not `doubleSided` | Grass/leaves **visible from one side only** — reads as random missing patches as you turn | `glbaudit.py` reports `doubleSided` per material; only 19 of 2382 were double-sided in the browser export | `bakelib` factors (`doubleSided` comes from `use_backface_culling`) |
| **C10** | ETC1S/KTX2 on alpha-tested textures | Grass alpha **dissolves into noise** — worse than before compression | Only applies once KTX2 lands (opt. plan W3.1); use UASTC for `MASK` | KTX2 encode step |
| **C11** | `BLEND` instead of `MASK`/`OPAQUE` | Foliage/glass **draws through buildings**, sort order flickers | Measured: 7 `BLEND` materials in the browser export | Producer material setup |
| **C12** | Zero-length vertex normals | Patches of geometry **shade solid black** | Already reported: *"17 mesh(es) contain zero-length vertex normals — will shade black"* in `manifest.json` warnings | Producer geometry fix |
| **C13** | Missing normal maps | Everything reads **flat and plasticky** under a moving sun | Measured: **2343 / 2382** textured materials have no normal map (`glbaudit` W1) | Producer / bake step |
| **C14** | Bake resolution too low for the surface a driver stares at | Specific materials **blurry** while others are sharp | `textures_manifest.json` records `texelDensityPxPerM` per texture; the export log already prints the three softest materials | `bakelib.TILES` / `resolution_for` |
| **C15** | Lighting/tonemap mismatch | Everything "looks wrong" in a way no texture change fixes | Compare a grey-card render: Blender AgX vs engine tonemapper | Engine |

**My ranking of most-likely-true, given the code:** **C3** (your own exporter warns about it),
**C1/C2** (unknown loader + the whole pipeline depends on texture transforms), **C13**
(measured, 98 % of materials), **C8 + C9** (explains "grass not rendering well" precisely),
then C5 and C7.

---

## 3. Building facades — the detail

### 3.1 C3: the `COLOR_0` slot problem (highest confidence)

Your own export code raises this as a warning:

> *"COLOR_0: N material slot(s) carry per-face variation that Blender's glTF writer drops (it
> only serialises slot 0 of a multi-material mesh). Facade palette variety on those slots will
> not reach the engine."*

The architecture makes it unavoidable as written: `bakelib` bakes **one tile per material**, and
what a tile cannot hold — per-building palette tint, macro variation, wheel polish — is carried
as vertex colour by `vertexcolor.py`. Buildings are merged into multi-material meshes
(`vegetation.py` and friends build `md["mats"]` lists), so every material past slot 0 loses its
tint. Result: **the tile survives, the variety does not** — a city of identically-coloured
buildings, which is exactly what "building textures not rendering well" looks like when you
expected variety.

Three fixes, in increasing cost and increasing quality:

1. **Split by material at export** — one mesh per (material, cell) instead of multi-material
   meshes. Every mesh then has its variation in slot 0. This composes perfectly with the
   optimization plan's W2 (cell partition) and W1 (`join()` per cell), so **do it there and get
   this for free.** Recommended.
2. **Bake tint into a palette texture** and index it per-building via UV2 — more work, but it
   also removes the `COLOR_0` dependency entirely, which de-risks C4.
3. **Pre-multiply the tint into the baked base colour** per variant — simplest, but multiplies
   material count, which fights the optimization plan directly. Avoid.

### 3.2 C1/C2: texture transforms

Every baked material relies on a `Mapping` node scaled `1/T` to turn metre-space UVs into tile
space, which the exporter emits as `KHR_texture_transform`. That is a correct, spec-compliant
choice — and a fragile one:

- If the loader ignores the extension, a 5.2 m facade tile is sampled as if the UVs were
  already normalized, so a wall spanning 40 m of UV space wraps 40× or clamps to one texel
  depending on wrap mode. Either way: garbage.
- three.js *does* support it, but through `texture.repeat/offset/rotation` — and it supports
  **one transform per material**, taken from the base colour map. If normal and ORM carry a
  *different* transform (they can, since they are baked per map), those maps tile wrong. Custom
  shaders, `onBeforeCompile` patches, or any place the game clones a material and reassigns
  `.map` will drop the matrix silently.

**The robust fix is to stop depending on the extension**: flatten the transform into
`TEXCOORD_0` at bake time (optimization plan W1.1). It is one ~40-line gltf-transform function,
it removes an entire class of loader-compatibility risk, **and** it is the keystone step that
lets 2 382 materials collapse to under 40. This is the single highest-value change in either
document — it fixes a fidelity bug and the FPS bug with the same code.

### 3.3 C13: normal maps

Measured: **2343 of 2382** textured materials in the browser export have no normal map. The
Blender bake path is better (it bakes a `normal` map per material and can derive one), but the
audit rule exists for a reason: without normals, a moving sun produces no surface response and
facades read as printed paper. Check whether your file trips W1 and, if the maps are present in
the file, whether the engine is binding them.

### 3.4 C5/C14: bake quality on facades specifically

- `_JPEG_KINDS = {"baseColor"}` means facade base colour is **always JPEG**, at any
  resolution. Chroma subsampling on the high-contrast window grid of a facade tile is the worst
  case for JPEG. Options: raise quality to ~95, switch facades to PNG, or (best) go straight to
  **KTX2/UASTC** and skip the intermediate lossy step entirely.
  (`emissive` was in this set and has been moved to PNG unconditionally: it is a hard-edged
  *mask*, ringing on it is emitted light smeared across the wall, and a nearly-black map is
  what PNG compresses best anyway. See C16.)
- `_FACADE_TILE = (0.0, 5.2, 0.0, 6.4)` at `MED` (256 px/m) resolves to 2048² → ~320 px/m.
  Sharpness is not the facade problem; **bytes are** (optimization plan W3.2 caps this). Do not
  raise `texture_detail` to `HIGH` chasing this symptom — it will cost 2× VRAM and fix nothing.
- The export already prints the three softest materials at bake time. Use that log, not
  guesswork, to decide whether any material genuinely needs more density.

---

## 4. Grass and foliage — the detail

Foliage is alpha-tested crossed cards: `vegetation.py` builds *"Grass tufts → crossed alpha-card
quads (2 faces / 8 verts each)"* with material `grass_card`, shrubs as `leaf_card`, and
`matlib` generates the blade-fan alpha texture in-process with `blend_method = "CLIP"`,
`alpha_threshold = 0.5`. `bakelib` correctly forces `alphaMode: MASK` + `alphaCutoff` rather
than letting a bare Alpha link export as `BLEND` — that part is right and should not be touched.

What breaks anyway:

1. **C8 — mip-level alpha shrinkage.** Averaging an alpha mask down and *then* thresholding at
   0.5 systematically reduces coverage: a tuft that is 40 % opaque pixels at mip 0 falls below
   the cutoff at mip 3 and vanishes. Grass therefore **thins out with distance** and the verge
   looks bald 40 m ahead — the classic "grass not rendering" symptom. Fixes: generate
   alpha-coverage-preserving mips (rescale each mip's alpha so thresholded coverage matches
   mip 0), *or* lower the cutoff per mip, *or* switch distant bands to a ground-texture tint
   (optimization plan W7 does this anyway for fill rate).
2. **C9 — one-sided cards.** `doubleSided` is derived from `not use_backface_culling`. A crossed
   card viewed from behind with backface culling on is simply gone, so turning the car makes
   grass appear and disappear. Only 19 of 2382 materials were double-sided in the measured
   export. Assert `doubleSided == True` for every `MASK` foliage material in `glbaudit`.
3. **C10 — ETC1S will make this worse.** When KTX2 lands, ETC1S encodes alpha in a separate,
   coarse slice; on a thin blade mask it dissolves. Use **UASTC** for every `MASK` material.
   This is already an explicit exception in the optimization plan's W3.1 — do not lose it.
4. **C11 — the 7 `BLEND` materials.** `BLEND` disables depth write, so those surfaces draw
   through buildings and re-sort every frame. Convert to `MASK` or `OPAQUE`.
5. **Grass merged city-wide has no LOD and no culling.** Both fixed by the optimization plan's
   W2/W5/W7; the fidelity payoff is that once foliage is instanced per cell you can afford
   *more* grass near the car, which is where it is actually seen.
6. **Filtering.** Alpha-tested foliage without anisotropic filtering sizzles badly at the
   grazing driver angle. Set `anisotropy` to 4–8 on foliage samplers (C7).

There is also a known-good precedent to reuse: `PLAN.md` §Phase 7 records that leaf cards
interpenetrating their opacity core caused 377 flicker pairs and was fixed by
`props_gen.CORE_CLEAR`. If you add new foliage LOD rungs, re-run `test_flicker.py` — the same
class of bug returns whenever a card and a solid share a volume.

---

## 5. Phases

### R0 — Reproduce and classify · ~0.5 session · **blocking**

Fidelity bugs get fixed once per *cause*, not once per *screenshot*. Build the evidence first.

- [ ] Run `glbaudit.py <your-export>.glb` and record every `FAIL`/`WARN`. It already tests C1
      (extensions), C9 (`doubleSided`), C11 (`alphaMode`), C12 (missing NORMAL), C13 (missing
      normal maps), and material/texture counts.
- [ ] Save the **Blender export log** — it already prints COLOR_0 hits, the
      `slots_dropped_by_exporter` count (C3), the number of materials baked, and the three
      softest materials (C14). This one file answers three rows of the triage table.
- [ ] Capture **matched A/B screenshots**: Blender EEVEE/Cycles vs. in-game, from three fixed
      cameras — a facade at ~8 m, a verge at ~3 m, and a junction at driver height. Reuse the
      fixed A/B cameras `test_offline_scene.py` already defines so the comparison is
      reproducible.
- [ ] Author a tiny **diagnostic GLB** (one quad per case: known texture transform, known
      `COLOR_0`, known 50 % grey, known alpha mask) and load it in the game. This isolates
      links 6–7 from everything upstream and settles C1, C2, C4, C6 in one shot.
- [ ] Write down, per triage row, **true / false / unknown**.

**Exit:** a filled-in triage table. **Gate:** do not start R1 with more than two `unknown` rows —
the diagnostic GLB exists to eliminate them, and guessing here costs a whole phase.

### R1 — Transport hardening · ~1.5 sessions · runs **in parallel with optimization P1**

Same bake step as the FPS work, so land them together.

- [ ] **Flatten `KHR_texture_transform` into `TEXCOORD_0`** (fixes C1 + C2, and is optimization
      W1.1). Highest value change in either plan.
- [ ] Split multi-material meshes per material at export so `COLOR_0` survives (fixes C3;
      composes with optimization W2).
- [ ] Add `glbaudit` rules for C9 (`MASK` must be `doubleSided`), C11 (no `BLEND` on foliage),
      C6 (declare colour space per slot), C2 (all slots must share one transform).
- [ ] Fix the 17 zero-length-normal meshes (C12) at source.
- [ ] Base colour to PNG or KTX2/UASTC instead of JPEG for facade-family materials (C5).

**Exit:** the diagnostic GLB renders identically in Blender and the game; facade tint variety is
visible in-game; no `FAIL` from `glbaudit`; the A/B facade screenshot matches within a
per-region mean-brightness tolerance (see R4).

### R2 — Foliage correctness · ~1 session

- [ ] Alpha-coverage-preserving mip generation for `grass_card` / `leaf_card` (C8).
- [ ] Assert and enforce `doubleSided` on all foliage (C9).
- [ ] UASTC (never ETC1S) for every `MASK` texture in the KTX2 step (C10).
- [ ] Convert the `BLEND` materials to `MASK`/`OPAQUE` (C11).
- [ ] Anisotropic filtering ≥ 4 on ground and foliage samplers (C7).
- [ ] Re-run `test_flicker.py` — it gates on **< 100 ppm** against a measured 555 ppm baseline,
      so treat a regression as a hard stop, not a note.

**Exit:** grass coverage measured at 5 m / 20 m / 50 m / 100 m falls off smoothly with no
cliff; no foliage visible through a building; no sizzle on the driving camera path.

### R3 — Shading parity · ~1 session

Everything above makes the *data* correct. This makes it *look* the same.

- [ ] Grey-card + Macbeth-style swatch comparison, Blender vs engine; document the tonemapper
      and exposure the game must use to match `lighting.py`'s AgX + contrast look (C15, C6).
- [ ] Confirm normal-map handedness and green-channel convention end to end (C13/C2). A flipped
      green channel is invisible on a static render and obvious under a moving sun.
- [ ] Sun direction / intensity handoff: `lighting.py` owns the Blender rig; the game needs the
      same elevation/azimuth or the whole city's contact shading is wrong.
- [ ] Decide and document where ambient occlusion comes from in-engine — the bake folds AO into
      base colour (per `bakelib`), so adding SSAO on top double-darkens every crevice.

**Exit:** the three A/B camera pairs match within tolerance on mean brightness per region
(sky / road / facade / foliage) — the pixel-assert idea already sketched in `PLAN.md` §3.9.

### R4 — Gate it · ~0.5 session

- [ ] Promote the A/B region-brightness comparison to an automated check on the offline fixture.
- [ ] `glbaudit --strict` in `.forgejo/workflows` so a transport regression fails the PR
      (shared with optimization P6).
- [ ] Add a short **"glTF transport contract"** section to `SPEC.md`: which extensions the game
      guarantees to honour, which vertex attributes are required, and what the loader must do
      with `COLOR_0` and colour spaces. Every bug in §2 exists because that contract is
      implicit.

**Exit:** a fidelity regression cannot merge, and the contract is written down.

### Schedule against the FPS plan

```
opt: P0 ──► P1 ─────────► P2 ──► P3 ──► P4 ──► P5 ──► P6
fid: R0 ──► R1 ──► R2 ──► R3 ─────────────────────────► R4
          └ shared bake step ┘                     └ shared gate ┘
```

R0 + R1 + R2 ≈ **3 sessions** and, together with optimization P1, produce the milestone worth
showing: a city that runs at 60 FPS *and* looks like the Blender render.

---

## 6. Risks

| Risk | Mitigation |
|---|---|
| Fixing symptoms instead of causes because two causes share a symptom | R0 is blocking; the diagnostic GLB isolates links 6–7 from 1–5 |
| Flattening texture transforms breaks a material that shares an atlas | Flatten *before* atlasing; assert wrap mode vs. UV range in `glbaudit` |
| Splitting multi-material meshes multiplies draw calls | It only splits *within* a cell, and `join()` per cell re-merges by material — net draws go down, not up |
| Alpha-coverage mips make near grass too dense | Tune against the 5/20/50/100 m coverage measurements from R2, not by eye |
| KTX2 introduces new artifacts on data maps | UASTC for normals and all `MASK`; ETC1S only for opaque base colour |
| Shading parity work drifts into an open-ended art pass | R3's exit is a numeric tolerance on four regions, nothing more |
| Chasing quality with `texture_detail: HIGH` | Explicitly out of scope: it costs 2× VRAM (optimization R2) and fixes none of C1–C13 |

---

## 7. The one-line version

> The bake system already solved "everything is white". What is left is a handful of **contract
> breaks between the exporter and the loader** — a texture transform that may not be honoured,
> per-face tint dropped on material slots past the first, missing normal maps, and alpha-tested
> foliage that mips itself out of existence. Every one is small; none is visible in Blender; the
> single fix that helps most (**flatten texture transforms into UVs**) is also the keystone of
> the FPS plan.

---

## 8. Implementation log

Three of the candidate causes turned out to be **real, present defects in the browser /
API path**, and all three were found by tooling built for the FPS plan rather than by
looking at screenshots. Full engineering detail is in
[dart-racer-optimization-plan.md §10](dart-racer-optimization-plan.md#10-implementation-log).

### 8.1 Confirmed and fixed

| # | Verdict | What was actually wrong | Fix |
|---|---|---|---|
| **C2** | **TRUE — two instances** | (a) The road/sidewalk repeat loops set only `map` and `normalMap`, leaving the shared `mr` texture at repeat 1 — **a 1 m period against the albedo's 6 m, so roughness detail tiled six times too fast on every road in the city** (2.4× on sidewalks). (b) `roadMaterial()`'s per-segment UV jitter was applied to `map` and `normalMap` only, so roughness slid out of register with its own albedo by the jitter amount. Both invisible in a still, both a crawling shimmer under a moving sun. | `src/materials/library.ts` — every attached map takes the same repeat and the same offset |
| **F3 (new rule)** | **TRUE** | The pitched-roof fan in `src/procgen/buildings.ts` built `position`-only geometry and was assigned a *textured* roof material. **182 roof primitives had no `TEXCOORD_0`, so the texture could not be sampled at all** — every gabled, hipped, pyramidal, mansard and skillion roof in the city fell back to its white `baseColorFactor` and rendered as a flat untextured slab. | Planar-XZ UVs in metres, matching the pipeline convention |
| **C3** | **TRUE, fixed as a side effect** | 2 324 of 2 378 meshes were two-slot buildings, so per-face variation on slot 1+ could never reach the engine. | `optimizeScene.ts` now splits multi-material meshes per slot, making every piece slot 0 of its own mesh. (On the *Blender* path this was already handled — `bakelib.game_material` declares the colour attribute to move the exporter onto its `MATERIAL` path. The warning still in `export_game.py` refers to the older `ACTIVE` path.) |
| **C1** | **Mitigated, not merely diagnosed** | Rather than hope the loader honours `KHR_texture_transform`, the dependency is now removed: `optimizeScene.ts` bakes the transform into UVs at source, and `tools/glb/flattenTextureTransform.mjs` does it post-hoc for bundles from elsewhere. On the fixed export **0 materials** rely on the extension. | Both paths |
| **C16** (not in the §2 triage) | **TRUE — this is the whole-building night glow** | glTF has no emission-strength *map*: emission is `emissiveFactor × emissiveTexture × KHR_materials_emissive_strength`. `matlib._build_wall` puts the lit-window mask on Emission **Strength** and leaves Emission **Color** a flat warm `#ffd9a0`, and `bakelib` baked the **colour socket alone** — so the mask was discarded and the baked tile was uniformly warm on every texel. `game_material` then multiplied that same glow colour in a second time as the factor, and forced strength to 1.0 because `_const()` had read the *linked* strength socket's leftover default of 0.0. Measured on a Prague export: every facade emitted over **100%** of its surface, so at night whole buildings glowed cream. | `bakelib` bakes the **radiance** (colour × strength) normalised by its measured peak, with the peak handed to `KHR_materials_emissive_strength` and the factor left neutral (`emissive_plan`). Facade emission went 100% → **4.4%** of the tile, curtain wall → 18.6% |
| **C17** (not in the §2 triage) | **TRUE — and it is the producer-side half of C1** | A bake target image only ever covers UV 0..1, but `make_bake_plane` unwrapped the plane to the tile *in metres* (0..5.2 on a facade). Four fifths of the plane therefore sat outside the image and **only the first square metre of every tile was ever written**. Measured on the facade tile: `frac(v/3.2)` never exceeded 0.31, so the window band (0.31..0.69) was never entered — facades baked as blank plaster with **no windows at all**, then got stretched over 5.2 × 6.4 m by a correct-looking sampler transform. This is exactly C1's "a tiny corner crop of the tile" symptom, with the cause on *our* side of the contract, not the loader's. | Plane unwraps to 0..1; `bakelib._remap_uv_to_metres` puts the metres back inside the material as the exact inverse of the exported sampler transform. Facade base-colour window area 0.2% → **17.0%** (the geometric truth is 17.5%) |

### 8.2 Now detected automatically, not yet fixed

`glbaudit.py` gained fidelity rules so these stop being invisible. On the Prague
sample they currently report:

| Rule | Cause | Sample verdict |
|---|---|---|
| **F5** | C9 — an `alphaMode: MASK` material that is not `doubleSided`; crossed foliage cards vanish from one side | clean |
| **F6** | C2 — a material whose texture slots disagree on `KHR_texture_transform` | clean (was the road bug above) |
| **W5** | C11 — `alphaMode: BLEND` has no depth write, so it sorts badly and draws through buildings | **7 materials** — still to convert |
| **W6** | C1 — reliance on `KHR_texture_transform` at all | 0 on the fixed export; 2 345 on the baseline |
| **B4** | The VRAM number the file size hides | needs a pixel count, so a PNG/JPEG/KTX2 header reader was added |

**C10 is pre-empted rather than fixed:** `tools/ktx2-encode.mjs` routes every `MASK`
material to UASTC and never ETC1S, so the grass-dissolve failure cannot be introduced
when KTX2 lands. Verified on the sample — it correctly routes the one MASK texture and
all 21 data channels to UASTC. The encoder itself is **blocked on the native `toktx`
binary**, which is not installed here, so that path is written but unexercised.

### 8.3 Still unverified — and why

**C1/C2/C4/C6/C7/C15 cannot be closed from this repository.** They live in links 6–7 of
the chain in §1, inside the Dart Racer engine, and I have no visibility into it. The
work above removes the *dependency* that made C1/C2 dangerous, but the diagnostic-GLB
step (R0) is still the only thing that settles how your loader handles `COLOR_0`,
colour spaces, and sampler filtering.

**No visual A/B was performed.** Every claim above is a structural assertion — a
missing attribute, a mismatched repeat, a dropped extension — verified by reading the
glTF, not by comparing renders. Fixes 1–3 are the kind whose effect is obvious in
motion and near-invisible in a still, so R0's fixed A/B cameras and R3's grey-card
parity check remain the right next step, and they have not been run.

### 8.4 Outstanding

- **R0** entirely: the diagnostic GLB, the A/B screenshots, the filled-in triage table
  for links 6–7.
- **R2** entirely: alpha-coverage-preserving mips (C8), `doubleSided` enforcement,
  anisotropic filtering, converting the 7 `BLEND` materials (C11).
- **R3** entirely: tonemap/exposure parity, normal-map green-channel convention,
  double-darkening from AO-on-AO.
- **C5** (JPEG base colour above 512 px) — untouched; superseded in practice if KTX2
  lands, since the intermediate lossy step disappears.
- **C13** (missing normal maps) — the audit reports 52 of 63 textured materials still
  have none.
