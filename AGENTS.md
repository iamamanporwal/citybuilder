# AGENTS.md — citybuilder

Operating brief for anyone working in this repository, human or agent.

Canonical estate docs live in `rtracer-members/rtracer-app`:
`docs/strategy/STRATEGY_INDEX.md` and `docs/contracts/CONTRACT_INDEX.md`.

## What this is

Part of the rTracer platform (`rtracer-members/citybuilder`).

## Build

```bash
npm install
npm run build
npm test
```

The build script is: `tsc && vite build && npm run build:api`

Built output goes to **`dist/`**.

> In non-interactive environments set `COREPACK_ENABLE_DOWNLOAD_PROMPT=0`.
> Otherwise corepack's package-manager download prompt aborts the install
> silently and the build then fails with `vite: not found`.

## Blender add-on (`experiment-blender-plugin/`)

Only `build.py`, `matlib.py`, `export_game.py`, `bakelib.py`, `vertexcolor.py`,
`__init__.py` may import `bpy`; every other module is pure stdlib and self-tests
outside Blender. CI runs them collectively — run it before pushing:

```bash
npm run test:selftests                 # every bpy-free module's self-test
npm run audit:glb -- <bundle>/city_scene.glb --strict
```

Two rules that are easy to break silently:

- **The export must bake.** Blender's glTF writer only translates an image or a
  constant on a Principled socket, so an unbaked export drops every procedural
  graph and loads in-engine as a white city — with no warning.
- **Bump `blender_manifest.toml` and rebuild the zip together**, and update the
  version in `README.md`, its install/build commands, and the `__init__.py`
  changelog docstring in the same commit. A zip whose name and manifest disagree
  installs a stale add-on.

Budget numbers (draw calls, materials, texture VRAM) are contracts, not
guidelines: [docs/dart-racer-optimization-plan.md](docs/dart-racer-optimization-plan.md) §2.
`glbaudit` enforces them and CI fails on a regression.

## Never

- Commit secrets, `.env` files, tokens or keys. If one lands, rotate it —
  history is not a hiding place.
- Force-push shared branches.
- Hand-edit generated catalogs; regenerate them.

## Conventions

- Work through pull requests. `main` is what deploys.
- Imperative commit subject; explain *why* in the body.
- Behaviour change ships with a test in the same commit.

---

_Generated 2026-07-25 from this repository's own build configuration._
_Correct it in place — a wrong brief is worse than none._
