# CityBuilder

**Turn real map data into an editable, game-ready 3D city — in the browser, from an API, or inside Blender.**

CityBuilder ingests OpenStreetMap data for any area in the world and deterministically builds a fully separated, semantically tagged 3D scene: framed roads with curbs, sidewalks, lane markings and crosswalks; extruded buildings with data-driven facades and shopfronts; traffic devices, street trees and props. Every object is individually selectable and carries provenance. Buildings can be upgraded one click at a time — kept procedural, replaced with a generated model, or swapped for a library/uploaded `.glb` — and the whole scene exports as a **game bundle**: visual GLB, physics colliders with per-surface friction, a drivable-surface subset, minimap, road semantics, and a spawn point.

The browser editor needs **no backend, no API keys, no configuration** — clone, install, run.

![Area picker — select any area in the world on a live map](docs/screenshots/01-area-picker.png)
*The area picker: search a place, drag/resize the selection rectangle (max 12 km²), toggle data layers, and build. Bundled Lower Manhattan and Prague samples work fully offline.*

---

## Three ways to use it

| Surface | What it is | Entry point |
|---|---|---|
| **Browser editor** | The full SPA: pick an area, build, inspect, edit, replace, drive, export. No keys required. | `npm run dev` → [http://localhost:5173](http://localhost:5173) |
| **World API** | `POST` a bbox, get back a CDN-hosted, Draco-compressed map bundle a game downloads at runtime. Deterministic cache: same bbox+options → same id, generated once. | [docs/world-api.md](docs/world-api.md) · [api/v1/maps/](api/v1/maps/) |
| **Blender add-on** | A standalone Blender 4.2+ extension (v0.9.8) that builds the same kind of city natively in Blender, for Cycles renders and DCC work, and exports a baked, budget-audited game bundle. | [experiment-blender-plugin/](experiment-blender-plugin/) |

All three share the same design rules — deterministic geometry, locked roads, ODbL attribution stamped into every export — and the API and CLI share the *actual* pipeline code with the browser app ([src/headless/generate.ts](src/headless/generate.ts) mirrors [src/app/buildCity.ts](src/app/buildCity.ts), and both export through [src/export/bundle.ts](src/export/bundle.ts), so artifacts are byte-compatible).

---

## Quick start

Requires **Node 22+** (see [.nvmrc](.nvmrc)) and npm.

```bash
git clone https://everything.hereandmore.com/rtracer-members/citybuilder.git
cd citybuilder
npm install
npm run dev        # → http://localhost:5173
```

No API keys or configuration needed. Click **Load sample · Lower Manhattan** (or **Prague**) to build fully offline, or search any city and **Build this area** for a live Overpass fetch.

Want a map without a browser?

```bash
npm run generate -- --sample prague --bake          # → export/<slug>/ (full bundle)
npm run generate -- --bbox 50.084,14.402,50.092,14.42 --name "Prague test"
```

---

## Vision

> This section describes where the project is headed. Items here are **not yet implemented** unless also listed under "Current features."

CityBuilder is evolving into an **Asset Management Platform for building realistic, game-ready cities**. Today it uses OpenStreetMap as the foundation for creating and editing real-world map data. Over time it will grow into:

- **A central Asset Library** — import, organize, tag, search, and reuse assets across projects.
- **AI-powered asset generation** — real image-to-3D providers (the generation pipeline, job queue, caching, and review flow already exist; the GPU backends are pending).
- **Expanded procedural generation tools** — richer, controllable generators beyond the current road/building/prop systems.
- **A complete import/export asset pipeline** — structured formats for moving city data in and out of engines and toolchains.

The long-term goal: become the **single source of structured city data that AI agents can use to automatically generate high-quality, realistic game worlds** — roads, buildings, props, vegetation, metadata, and other assets included.

---

## Features

### Current (implemented and working)

| Area | What you get |
|---|---|
| **Pick any city** | Full-screen Leaflet map (CARTO basemap), Nominatim place search, draggable/resizable selection rectangle with live km labels and a **12 km²** cap (larger areas fetch via tiled Overpass queries), per-layer toggles. Live Overpass fetch with three-mirror fallback; last city cached in `localStorage`; bundled offline samples of Lower Manhattan and Staré Město, Prague. |
| **OSM → City Graph** | `ingestOverpass` normalizes raw OSM into an internal City Graph in a local ENU meter frame. Water is **whitelist-only** (coastline seas are stitched and clipped; fountains/pools/streams become props or are dropped), building heights resolve from tags → levels → estimate, and buildings are tiered landmark / notable / generic. Traffic devices (signals, stops, give-way, speed signs) are ingested with position and heading. |
| **Context resolver** | A declarative **Content Matrix** (region packs, facade rules, road rules, climate tree pools, zone props) is combined with live adapters — Nominatim region, climate heuristic, GBIF tree species — each with graceful fallback. Every resolution records confidence and a provenance trail visible in the Inspector. |
| **Building Recognizer** | One `AppearancePlan` per building from a fallback chain: structured priors (OSM tags + region + Wikidata style + massing) → descriptor (VLM over a reference photo, or synthesized from priors) → concrete material sets and a build path, plus a recommended on-demand upgrade. Descriptors and plans are cached per building. |
| **Procedural generation** | Deterministic (seeded per feature id): framed road corridors — smoothed centerlines, carriageways, raised sidewalks, curbs, grass verges, region-correct lane markings, crosswalks, junction pads and consolidation, bridges and tunnel portals, wear decals with a non-overlap planner; a network **elevation solve** so bridges and ramps sit at plausible heights; extruded buildings with courtyard holes, gabled/hipped/pyramidal roofs and procedural PBR facades; **shopfronts** with real glazed cavities on street-facing walls; instanced multi-species trees and roadside vegetation; zoning-aware street furniture. |
| **Editor** | Orbit / fly / **drive** cameras (press `D` for eye-level validation at ~1.5 m), click and shift-click selection, move/rotate/scale gizmos with snapping, searchable hierarchy grouped by type with provenance dots and visibility toggles, inspector with numeric transforms, full command-based undo/redo, sun/time-of-day slider, FX preview. Roads are locked — never editable or replaceable. |
| **Physics** | Rapier colliders built from the scene ([src/physics/](src/physics/)): merged trimesh nodes grouped by physics behaviour, per-surface friction/restitution, water as sensors, plus a collider lint/audit. The drive camera runs against the real collider set, so what you drive is what the game gets. |
| **Click-to-replace** | Select a building → see its real-world reference (Wikidata photo, Google Maps + Street View links) → choose a provider. *Keep procedural* is always free; *Generate 3D* runs an async job with progress, slot-hash caching, and an approve/revert review flow (**simulated locally** — see below); *Upload .glb* and *Search Sketchfab library* are real: parsed, auto-scaled, grounded, and fitted into the slot. |
| **Quality gates** | Automatic lints after every build: road-consistency, flicker/depth-precision invariants, coplanar-overdraw, geometry lint, a water audit, a collider audit, a traffic audit, and a variety linter (repeated facade/tint detection) — results shown in the Inspector and re-checked at export. |
| **Export** | One click (or one API call) produces the full game bundle: `city_scene.glb` (visual), `city_collision.glb` (colliders with semantics + physics materials in glTF `extras`), `city_surface.glb` (drivable-only subset for wheel raycasts), `citymap_minimap.glb`, `city_semantics.json` (v3 — centerlines in true meters, speed limits, lanes, one-way, turn lanes, roundabouts, cross-sections, traffic devices), `citymap_spawn.json`, and a texture manifest. Optional Draco compression. |

![The 3D editor — hierarchy, viewport, inspector with build context and lint results](docs/screenshots/02-editor.png)
*The editor after building a sample: searchable hierarchy (left), procedural city with roads, parks, and tiered buildings (center), city report with build context, adapter provenance, and linter findings (right).*

### Simulated or stubbed (code paths exist, backends pending)

- **AI generation (`Generate 3D`)** — the job queue, progress UI, slot-hash caching, and approve/revert flow are fully implemented, but the worker is a local simulation that produces an enhanced procedural variant. Wiring a real GPU endpoint replaces one function (`runGeneration()` in [src/gateway/providers.ts](src/gateway/providers.ts)).
- **Meshy provider** — entry exists in the provider menu, disabled until an API key is added.
- **CLIP-based visual matching** and **ESA WorldCover rasters** — declared adapters; land cover is currently OSM-derived.

### Planned (vision — not yet started)

- Central asset library UI with tagging, search, and cross-project reuse
- Tiling/LOD streaming for whole-city scale, richer props
- Structured city-data API for AI agents to consume beyond the current map bundle

---

## Screenshots

| | |
|---|---|
| ![Area picker](docs/screenshots/01-area-picker.png) *Pick any area in the world* | ![Editor](docs/screenshots/02-editor.png) *Procedural city + quality lints* |
| ![Replace panel](docs/screenshots/03-selection.png) *Select a building → content resolution trail, real-world reference, provider menu* | ![Drive mode](docs/screenshots/04-drive.png) *Drive preview: eye-level validation with lane markings and street lighting* |

---

## World API

Turn any bounding box into a drivable 3D map the game downloads at runtime. Deployed on Vercel; artifacts live in Vercel Blob behind a CDN.

```
game ── POST /api/v1/maps {bbox, options} ──► job id (deterministic cache key)
game ── GET  /api/v1/maps/{id}            ──► generating | ready + manifest | failed
game ── fetch manifest.files.*.url        ──► GLBs + JSON from the Blob CDN
```

The same bbox + options always hashes to the same id, so a map generated once (≈10–60 s) is returned instantly forever after — teammates testing the same neighborhood hit the cache. Area cap is **12 km²** per request; Overpass fetch is tiled internally above 6 km².

The manifest is a versioned contract (`manifestVersion: 1`) whose `files` map onto the game's conform set — `environment`, `surface`, `collider`, `minimap`, `semantics`, `spawn`, `textures` — all Y-up, meters, 1:1 scale, origin at the area center.

**Full reference, including the manifest schema, auth, and a three.js + Rapier loading sketch: [docs/world-api.md](docs/world-api.md).**

Pull a deployed map (or a local export) into a Unity-ready bundle:

```bash
node tools/unity-export.mjs --api https://<deploy>.vercel.app --key $WORLD_API_KEY \
     --preset prague-core --out export/unity-prague
node tools/unity-export.mjs --from export/prague --out export/unity-prague   # local
```

Sample outputs live in [export/](export/).

---

## Blender add-on

[experiment-blender-plugin/](experiment-blender-plugin/) is a self-contained Blender extension (**v0.9.8**, Blender 4.2+, tested on 5.x) that builds a game-ready city natively in Blender from OSM: framed roads (curbs, sidewalks, verges, markings, crosswalks, junction pads), elevation (corridor solve + flat/hills/real DEM terrain), buildings with courtyard holes and gabled/hipped/pyramidal/dome roofs, procedural facade shaders with lit windows, **shopfronts** (glazed cavities with lit interiors, shelves, mullions, awning-fabric and poster libraries, neon tubes, and real OSM shop names as 3D lettering), landmark bridges, street props, vegetation, and one-click game export matching the app's bundle contract.

**The export bakes.** Blender's glTF writer can only translate an image or a constant on a Principled socket, so it silently dropped every procedural graph and wrote the socket default — a v0.9.4 export loaded in-engine as an entirely white city (measured: 37 of 67 materials). Since v0.9.5 the export bakes each material to metre-true tiles (`bakelib`), carries per-face variation as `COLOR_0` (`vertexcolor`), and gates itself on a GLB audit (`glbaudit`) that now also enforces the draw-call / material / texture-VRAM budget from [docs/dart-racer-optimization-plan.md](docs/dart-racer-optimization-plan.md). Resident VRAM is the number that matters and the file size hides it, since PNG/JPEG decompress to full RGBA on the GPU — so **export at Low for browser targets** until `toktx` is in the toolchain.

Its architecture rule keeps it testable: **only `build.py`, `matlib.py`, `export_game.py`, `bakelib.py`, `vertexcolor.py`, `__init__.py` may import `bpy`** — every other module is pure stdlib Python emitting a `MeshData` dict, so each self-tests with plain `python3`:

```bash
cd experiment-blender-plugin/citybuilder_osm && python3 shopfronts.py   # any pure module
npm run test:selftests                    # every pure module's self-test at once
npm run audit:glb -- path/to/city_scene.glb --strict
blender --background --factory-startup --python citybuilder_osm/matlib.py
blender --background --factory-startup --online-mode --python test_headless.py -- prague outdir
blender --background --factory-startup --online-mode --python test_bake.py -- outdir
```

See [experiment-blender-plugin/README.md](experiment-blender-plugin/README.md) for install/upgrade steps, [SPEC.md](experiment-blender-plugin/SPEC.md) for module contracts, and [PLAN.md](experiment-blender-plugin/PLAN.md) for the roadmap.

---

## Asset library & Sketchfab

Every OSM feature can be backed by a real 3D asset, selected deterministically and normalized to real-world size on placement. Assets come from bundled packs plus curated Sketchfab sets, all feeding one manifest and one pool system:

- **Pipeline packs** in `assets/library/<pack>/` — what the build actually places: `quaternius-downtown-city-megakit` (153 models, CC0), `kenney-city-kit-roads`, `toxsam-polygonal-mind` (991 CC0 models by Polygonal Mind, catalogued by ToxSam), and `sketchfab-curated`.
- **Staging** in [asset-library/](asset-library/) — raw downloaded packs plus a `.registry/` of source metadata, from which `build-manifest.mjs` labels and promotes assets.
- **Sketchfab** via the Data API — curated offline into a labeled catalog, and searchable live inside the editor.

**Tooling** (needs `SKETCHFAB_API_TOKEN`):

```bash
node tools/build-asset-manifest.mjs      # scan library → assets/manifest.json + coverage report
node tools/sketchfab-curate.mjs          # search each coverage gap → assets/sketchfab-catalog.json
node tools/sketchfab-fetch.mjs           # download the vetted drivable-street set, then re-scan
node tools/curate-kenney-roads.mjs       # label the Kenney road kit
node tools/curate-toxsam.mjs             # label the ToxSam/Polygonal Mind CC0 set
```

The scanner measures real geometry (bounding box in meters, triangle count), classifies each asset to OSM tags, groups them into weighted `(tag × style)` pools picked by `hash(feature_id)` — varied but deterministic — and flags anything unclassifiable, oversized, or over its polygon budget. Bundling the Sketchfab set took coverage from **10/24 → 18/24** pipeline tags (see [assets/coverage-report.md](assets/coverage-report.md)). Only permissive licenses (CC0 / CC-BY / CC-BY-SA) are surfaced; attribution is recorded in each pack's `NOTICE.md`, the manifest, and scene exports.

**Automatic placement (live):** the 2D→3D build places library models directly — real trees, street lamps, traffic signals, benches, bins, bus stops, and low/mid-rise **buildings** appear in the scene instead of procedural placeholders (instanced where possible, normalized to real-world size, sunk to grade). Both self-contained `.glb` and multi-file `.gltf` (with sibling `.bin`/textures) load. A **Library assets** toolbar toggle rebuilds the scene in place to compare procedural vs. library looks. Any feature without a matching library asset falls back to procedural, so nothing breaks.

**In the editor**, select a building or replaceable prop and choose **Search Sketchfab library** in the Replace panel: a live, license-filtered, poly-budgeted search returns a thumbnail grid; picking one downloads the model, fits it to the slot, and swaps it in with its license as provenance. The token stays server-side (Vite dev proxy); a static production build needs an equivalent backend proxy, and the feature disables itself gracefully if the proxy is absent.

---

## Tech stack

| Layer | Technology |
|---|---|
| Language | TypeScript 5.6 (strict) |
| UI | React 18 |
| 3D | Three.js 0.169 via React Three Fiber 8, drei, postprocessing |
| Physics | Rapier 3D (`@dimforge/rapier3d-compat`, `@react-three/rapier`) |
| 2D map | Leaflet 1.9 (CARTO basemap) |
| State | Zustand 4 (command-based undo/redo; Three objects live outside React in a registry) |
| glTF pipeline | `@gltf-transform/*` + `draco3dgltf` (dedupe, batch, Draco compression) |
| Headless rendering | `@napi-rs/canvas` (procedural textures without a browser) |
| Build | Vite 5 · Node 22 |
| Tests | Vitest 2 — 27 files, 238 tests |
| Deploy | Vercel functions + Vercel Blob (`api/v1/maps`) |
| Data | OpenStreetMap via Overpass API (3-mirror fallback), Nominatim, GBIF, Wikidata/Wikimedia, AWS Terrain Tiles (DEM) |
| Blender add-on | Pure stdlib Python + `bpy` (Blender 4.2+) |

---

## Architecture

The build is a one-way deterministic pipeline; the editor then operates on the resulting scene through a central store and object registry. The headless path reuses the same pipeline modules with DOM shims.

```mermaid
flowchart TD
    subgraph External["External services (public, no keys)"]
        OSM["Overpass API<br/>(3 mirrors, tiled)"]
        NOM["Nominatim<br/>(search + region)"]
        GBIF["GBIF<br/>(tree species)"]
        WD["Wikidata / Wikimedia<br/>(reference photos)"]
        DEM["AWS Terrain Tiles<br/>(elevation)"]
    end

    subgraph Pipeline["Build pipeline (src/app/buildCity.ts)"]
        ING["Ingest<br/>src/ingest<br/>OSM → City Graph (ENU meters)"]
        RES["Context Resolver<br/>src/resolver<br/>Content Matrix + adapters"]
        RCG["Recognizer<br/>src/recognizer<br/>priors → descriptor → plan"]
        PROC["Procedural generation<br/>src/procgen<br/>framed roads · buildings · terrain · props"]
        PHY["Colliders<br/>src/physics<br/>trimesh groups + friction"]
        REG["Scene registry<br/>src/scene/registry.ts<br/>id → mesh variants, generation cache"]
        LINT["Lints<br/>flicker · water · road · collider · variety"]
    end

    subgraph Editor["Editor runtime"]
        STORE["Zustand store<br/>src/state<br/>objects · selection · undo/redo · jobs"]
        R3F["R3F viewport<br/>src/editor<br/>orbit/fly/drive · gizmos · picking"]
        UI["UI panels<br/>src/ui<br/>hierarchy · inspector · replace · toolbar"]
        GW["Generation gateway<br/>src/gateway<br/>procedural · simulated AI · .glb · Sketchfab"]
    end

    subgraph Headless["Headless / API"]
        HL["src/headless<br/>generate + bake (DOM shims)"]
        API["api/v1/maps<br/>Vercel fn + Blob CDN"]
        CLI["tools/generate-city.ts<br/>npm run generate"]
    end

    EXP["Export bundle<br/>src/export/bundle.ts<br/>scene · collider · surface ·<br/>minimap · semantics · spawn"]

    OSM --> ING
    NOM --> RES
    GBIF --> RES
    DEM --> PROC
    ING --> RES --> RCG --> PROC --> REG
    PROC --> PHY --> REG
    REG --> LINT --> STORE
    STORE <--> R3F
    STORE <--> UI
    UI --> GW --> REG
    WD --> RCG
    WD --> UI
    STORE --> EXP
    ING --> HL --> EXP
    HL --> API
    HL --> CLI
```

**Key design decisions (as found in the code):**

- **City Graph as source of truth** — ingest adapters normalize any provider (Overpass today; the adapter contract allows others) into one schema in a local meter frame ([src/types.ts](src/types.ts)).
- **Determinism everywhere** — every procedural choice is seeded by feature id (`hash01`), so the same area always builds the same city, identical footprints share one generated asset, and the World API can cache on a content hash.
- **One pipeline, three surfaces** — the browser, the CLI, and the API all run the same modules; the headless path only swaps in DOM shims, and all three export through [src/export/bundle.ts](src/export/bundle.ts), so artifacts are byte-compatible.
- **Whitelist-only water** — only explicitly whitelisted OSM water features render as water; coastline seas are assembled to flood as few buildings as possible, and a water audit runs on every build ([src/resolver/waterAudit.ts](src/resolver/waterAudit.ts)).
- **Depth-precision discipline** — a logarithmic depth buffer plus a documented layer-height convention ([src/editor/depthConfig.ts](src/editor/depthConfig.ts)) keeps coplanar surfaces (road → markings → decals) flicker-free, enforced by tests.
- **Semantics travel with geometry** — collider nodes carry `collider.kind`, `semantics` and `physicsMaterial` in glTF `extras`, so a consumer rebuilds physics without a side channel.
- **Replace-in-slot** — a building's slot (position, footprint, height) is fixed; any provider result — generated, uploaded, or library — is scaled, grounded, and fitted into it, with approve/revert.
- **Roads are locked** — driving-grade road geometry is never part of the edit/replace flow.

### User workflow

```mermaid
flowchart LR
    A["Pick an area<br/>(map search + rectangle)"] --> B["Build<br/>(live Overpass fetch<br/>or offline sample)"]
    B --> C["Inspect the city<br/>(hierarchy · lints ·<br/>build context)"]
    C --> D["Select a building<br/>(real-world reference<br/>shown)"]
    D --> E{"Replace?"}
    E -->|Keep procedural| C
    E -->|"Generate 3D<br/>(simulated)"| F["Review job result<br/>approve / revert"]
    E -->|Upload .glb| F
    E -->|Sketchfab search| F
    F --> C
    C --> G["Drive preview<br/>(press D — eye level,<br/>real colliders)"]
    G --> H["Export bundle<br/>scene · collider · surface ·<br/>minimap · semantics · spawn"]
```

![Click-to-replace — a selected landmark with its resolution trail and provider menu](docs/screenshots/03-selection.png)
*The heart of the app: a selected building shows how its look was resolved (rule, inputs, confidence), links to its real-world reference, and offers the provider menu — keep procedural, generate, upload, or search the library.*

---

## Scripts

| Script | What it does |
|---|---|
| `npm run dev` | Vite dev server on port 5173 |
| `npm run build` | Type-check (`tsc`) + production build + API bundle |
| `npm run preview` | Serve the production build |
| `npm test` | Run the Vitest suites (27 files, 238 tests) |
| `npm run generate` | Headless city export CLI — bbox or bundled sample → full bundle on disk |
| `npm run bake` | Draco-compress an existing GLB bundle |
| `npm run concept` | Concept-image generator for the visual-director review flow (needs `REPLICATE_API_TOKEN`) |
| `npm run experiment:roads` | Framed-road experiment: build, check invariants, render a preview |
| `npm run framed-kit` | Generate the framed road/junction kit |

---

## Tests

`npm test` runs 238 tests across 27 files. They guard the invariants that are easiest to silently break — run them before and after touching the pipeline:

| Area | Suites |
|---|---|
| Water & terrain | `waterClassification`, `terrainCarve`, `terrainField`, `terrainIntegration` |
| Roads | `roadElevation`, `roadGrounding`, `roadScale`, `crossSection`, `corridorElevation`, `junctionConsolidation`, `landmarkBridge` |
| Rendering invariants | `flickerInvariants`, `coplanarOverdraw`, `geometryLint` |
| Physics | `colliders`, `colliderAudit` |
| Semantics & traffic | `trafficIngest`, `trafficSemantics`, `signMath`, `signPlacement` |
| Assets & recognizer | `assetManifest`, `recognizer` |
| Export | `exportOptimize`, `headlessExport.integ`, `pragueBuild.integ` |

Highlights of what they encode:

- **`waterClassification`** — whitelist-only water: lakes/rivers/seas render, fountains/pools/ditches never do; sea assembly refuses to flood buildings; bundled samples pass their water audit.
- **`terrainCarve`** — water is carved as real holes in the ground plane (no z-fighting ground faces beneath), sunk to the configured depth.
- **`flickerInvariants`** — the log depth buffer and layer-separation convention actually prevent flicker at the far plane; the decal planner never overlaps.
- **`headlessExport.integ`** — the headless path produces the full 7-file bundle with valid GLBs, distinct textures, and drivable-surface extras.

> Run `npm test` before touching anything in `src/ingest`, `src/procgen`, `src/physics`, or `src/editor/depthConfig.ts`. Blender add-on modules self-test separately (see above).

---

## Folder structure

```
citybuilder/
├── index.html                 # entry point
├── public/data/               # bundled Overpass samples (Manhattan, Prague)
├── api/v1/maps/               # World API: POST (generate) + GET (poll) Vercel functions
├── asset-library/             # license-clean downloaded asset packs + manifest
├── assets/                    # in-repo library packs, manifest, coverage report
├── export/                    # sample generated bundles (Unity, Prague)
├── docs/
│   ├── world-api.md           # World API contract
│   ├── screenshots/           # README screenshots
│   └── *.md                   # road/asset/vegetation engineering notes + RCAs
├── src/
│   ├── app/buildCity.ts       # build orchestrator (area / sample / cache → scene)
│   ├── ingest/                # Overpass fetch (mirrors, tiling, cache) + OSM → City Graph
│   ├── resolver/              # Content Matrix, context adapters, per-feature resolution, lints
│   ├── recognizer/            # building priors → descriptor → appearance plan
│   ├── procgen/               # deterministic geometry: framed roads, buildings, terrain, props
│   ├── materials/             # procedural PBR texture generation + material library
│   ├── physics/               # Rapier collider descriptors, materials, audit
│   ├── scene/registry.ts      # object id → mesh variants, generation cache, city graph
│   ├── state/                 # zustand stores: editor (undo/redo, jobs), drive HUD
│   ├── gateway/providers.ts   # provider menu: procedural / simulated AI / .glb / Sketchfab
│   ├── editor/                # R3F viewport, cameras (orbit/fly/drive), gizmos, depth config
│   ├── ui/                    # AreaPicker, Toolbar, Hierarchy, Inspector, ReplacePanel, …
│   ├── export/                # bundle, exporter, colliderGlb, semantics, spawn, optimize
│   ├── headless/              # browser-free generate + bake (DOM shims)
│   ├── server/                # World API handlers (maps POST/GET, job runner)
│   ├── __tests__/             # 27 suites (see Tests)
│   └── types.ts               # City Graph schema
├── tools/                     # CLIs: generate-city, bake, unity-export, asset curation, concept
├── experiment-blender-plugin/ # Blender extension (v0.9.8) + headless test matrix
├── citybuilder-prd.md         # full product spec
└── package.json
```

---

## Environment variables

The core app needs **none** — building cities from OSM uses only public, keyless endpoints (Overpass, Nominatim, GBIF, Wikidata, CARTO tiles, AWS Terrain Tiles), so `npm run dev` works with no `.env`.

Optional variables unlock specific features. Copy [.env.example](.env.example) to `.env` (gitignored) and fill in what you need:

| Variable | Purpose |
|---|---|
| `SKETCHFAB_API_TOKEN` | Enables the in-app **Search Sketchfab library** replace flow and the `tools/sketchfab-*.mjs` curation/fetch scripts. Injected server-side by the Vite dev server — never shipped to the client bundle. Get one at [sketchfab.com/settings/password](https://sketchfab.com/settings/password). |
| `REPLICATE_API_TOKEN` | Powers `tools/concept-image.mjs` (`npm run concept`), the concept generator behind the `visual-director` review flow. Get one at [replicate.com/account/api-tokens](https://replicate.com/account/api-tokens). |

Deployment-only (set on the Vercel project, not needed locally):

| Variable | Purpose |
|---|---|
| `WORLD_API_KEYS` | Comma-separated API keys accepted by the World API via `x-api-key`. **If unset the API is open** (dev mode) — set it before exposing a deploy. |
| `WORLD_API_CORS_ORIGIN` | Restrict CORS on the World API (defaults to `*` so browser games can fetch directly). |
| `WORLD_API_KEY` | Client-side key used by `tools/unity-export.mjs` when pulling from a deployed API. |

**Planned configuration** *(not yet implemented — today these are code-level switches in [src/gateway/providers.ts](src/gateway/providers.ts))*:

| Future setting | Purpose |
|---|---|
| Trellis GPU endpoint URL | Replace the simulated generation worker with a real image-to-3D service |
| Meshy API key | Enable the premium Meshy generation provider |

---

## Contributing

> No formal contribution process is set up yet (no CI, linting config, or issue templates — *to be documented*). Until then:

1. **Branch** from `main`, keep changes focused.
2. **Run `npm test`** before and after your change — especially if you touch ingest, procgen, physics, or depth configuration; the suites encode hard-won invariants (see [docs/water-and-flicker-rca.md](docs/water-and-flicker-rca.md) for why).
3. **Type-check** with `npm run build`.
4. **Preserve determinism** — procedural choices must be seeded by feature id, never by wall-clock time or unseeded randomness. The World API's cache correctness depends on this.
5. **Blender add-on:** keep `bpy` imports confined to `build.py` / `matlib.py` / `export_game.py` / `bakelib.py` / `vertexcolor.py` / `__init__.py`, run `npm run test:selftests` (every pure module at once), and rebuild the zip (its version must match `blender_manifest.toml`, and the README's install/build commands must name that zip).
6. **Respect licensing** — map data is © OpenStreetMap contributors (ODbL 1.0); attribution is shown in-app and stamped into exports. Only CC0/CC-BY/CC-BY-SA assets may be bundled. Keep it that way.

---

## Future roadmap

Ordered roughly by proximity; everything here is **planned, not implemented**.

| Horizon | Item | Notes |
|---|---|---|
| Near | Real AI generation | Wire a Trellis GPU endpoint into the existing job/cache/review flow |
| Near | Meshy provider | API integration behind the existing provider menu |
| Near | CI for the test suites | Both the Vitest suites and the Blender headless matrix are CI-able today |
| Mid | Tiling / LOD streaming | Whole-city scale (current slices render fully; PRD targets 3D Tiles) |
| Mid | Asset Library UI | Import, organize, tag, search, and reuse assets across projects |
| Mid | AI traffic on the semantics graph | `semanticsVersion: 3` already ships lanes, turn lanes, roundabouts and traffic devices |
| Far | Procedural generation toolkit | Controllable generators exposed as authoring tools |
| Far | City data platform for AI agents | The single structured source AI agents query to generate realistic game worlds — roads, buildings, props, vegetation, and metadata |

---

## License & attribution

Map data **© OpenStreetMap contributors, ODbL 1.0** — attribution is displayed in-app and embedded in every export manifest, and must be shown in any game that ships a generated map. Basemap tiles © CARTO. DEM terrain: Terrain Tiles by Mapzen/Tilezen via AWS Open Data; SRTM/3DEP courtesy USGS. Tree species data via GBIF; building reference photos via Wikidata/Wikimedia Commons. Bundled 3D assets are CC0/CC-BY/CC-BY-SA with attribution recorded in each pack's `NOTICE.md`.

*No project license file is present yet (to be documented).*

---

## Repository

- Primary: `https://everything.hereandmore.com/rtracer-members/citybuilder.git`
- GitHub mirror: [github.com/iamamanporwal/citybuilder](https://github.com/iamamanporwal/citybuilder)
