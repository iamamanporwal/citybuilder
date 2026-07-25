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
