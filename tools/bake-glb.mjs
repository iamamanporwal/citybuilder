#!/usr/bin/env node
// Post-process bake for exported GLBs — Phase P1 of
// docs/dart-racer-optimization-plan.md.
//
// Measured starting point on export/star-m-sto-prague/city_scene.glb:
//   59.1 MB · 4702 primitives · 2382 materials · 42 unique images · 821k tris
//   99 % of draw calls carry a median of 20 triangles → ≈47 ms/frame ≈ 21 FPS
//
// The pipeline, in the order the steps unlock each other:
//   1. flattenTextureTransform  — bake KHR_texture_transform into UVs. THE
//      KEYSTONE: while the per-object tiling scale lives on the texture, every
//      object needs its own material and steps 2–5 cannot fire at all.
//   2. dedup                    — collapse the now-identical materials/textures
//   3. palette                  — fold constant-factor-only materials into one
//   4. weld                     — 2.07 verts/tri → ~0.6; required before Draco
//   5. joinByCell               — merge per (128 m cell, material), so draw
//      calls drop WITHOUT giving every batch a map-sized bounding sphere
//   6. prune                    — drop what 1–5 orphaned
//   7. quantize + meshopt/draco — the byte win
//
// Usage:
//   npm run bake                          # ./city_scene.glb + collision + minimap
//   npm run bake -- path/to/a.glb b.glb   # explicit files
//   npm run bake -- --out dist/ *.glb     # write to a directory
//   npm run bake -- --cell 64             # cell size in metres (0 disables)
//   npm run bake -- --draco               # Draco instead of meshopt
//   npm run bake -- --no-join --no-weld   # skip individual steps when bisecting
//   npm run bake -- --strict              # exit 1 if the §2 budget is missed
//   npm run bake -- --json report.json    # machine-readable before/after
//
// KTX2/Basis is a separate step (tools/ktx2-encode.mjs) because it needs the
// native `toktx` binary; run it BEFORE this one so quantize/compression see the
// final textures.

import { NodeIO } from '@gltf-transform/core'
import { ALL_EXTENSIONS, KHRDracoMeshCompression, EXTMeshoptCompression } from '@gltf-transform/extensions'
import { dedup, prune, weld, join, palette, quantize, draco, meshopt } from '@gltf-transform/functions'
import draco3d from 'draco3dgltf'
import { MeshoptEncoder, MeshoptDecoder } from 'meshoptimizer'
import { existsSync, statSync, mkdirSync, writeFileSync } from 'node:fs'
import { basename, join as pjoin } from 'node:path'
import { flattenTextureTransform } from './glb/flattenTextureTransform.mjs'
import { joinByCell } from './glb/joinByCell.mjs'
import { summarize, checkBudget, formatSummary, fmtMB } from './glb/stats.mjs'

const DEFAULTS = ['city_scene.glb', 'city_collision.glb', 'citymap_minimap.glb']

function parseArgs(argv) {
  const files = []
  const opt = {
    outDir: null,
    // 256 m: measured with --sweep on the Prague sample as the smallest cell that
    // fits the 400-draw-call budget. See src/export/optimizeScene.ts for the table.
    cellSizeM: 256,
    draco: false,
    flatten: true,
    weld: true,
    join: true,
    palette: true,
    quantize: true,
    compress: true,
    joinExtras: true,
    strict: false,
    sweep: false,
    json: null,
  }
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (a === '--out') opt.outDir = argv[++i]
    else if (a === '--cell') opt.cellSizeM = Number(argv[++i])
    else if (a === '--json') opt.json = argv[++i]
    else if (a === '--draco') opt.draco = true
    else if (a === '--strict') opt.strict = true
    else if (a === '--sweep') opt.sweep = true
    else if (a.startsWith('--no-')) {
      const key = a.slice(5)
      if (key in opt) opt[key] = false
      else throw new Error(`unknown flag ${a}`)
    } else if (a.startsWith('--')) throw new Error(`unknown flag ${a}`)
    else files.push(a)
  }
  return { files, opt }
}

/** Role decides which budget rules apply and which steps are safe. */
function roleOf(file) {
  if (/colli(der|sion)/i.test(file)) return 'collider'
  if (/surface/i.test(file)) return 'surface'
  if (/minimap/i.test(file)) return 'minimap'
  return 'scene'
}

async function makeIO() {
  await MeshoptEncoder.ready
  await MeshoptDecoder.ready
  return new NodeIO()
    .registerExtensions(ALL_EXTENSIONS)
    .registerDependencies({
      'draco3d.encoder': await draco3d.createEncoderModule(),
      'draco3d.decoder': await draco3d.createDecoderModule(),
      'meshopt.encoder': MeshoptEncoder,
      'meshopt.decoder': MeshoptDecoder,
    })
}

export async function bakeOne(io, file, opt) {
  const role = roleOf(file)
  const inSize = statSync(file).size
  const doc = await io.read(file)
  const before = summarize(doc, inSize, { cellSizeM: opt.cellSizeM || 256 })

  // The collider GLB carries per-node physics semantics in glTF `extras`, and
  // the surface/minimap GLBs are already a handful of primitives. Only the
  // visual scene gets the merge treatment.
  const isVisual = role === 'scene'
  const steps = []
  const stepStats = {}

  if (opt.flatten) {
    stepStats.flatten = {}
    steps.push(flattenTextureTransform({ stats: stepStats.flatten }))
  }
  // dedup runs before palette so palette sees the real number of distinct looks.
  steps.push(dedup())
  if (isVisual && opt.palette) steps.push(palette({ min: 5 }))
  // weld before any join: joinPrimitives concatenates, it does not re-weld, and
  // Draco/meshopt both need shared indexed vertices.
  if (opt.weld) steps.push(weld())
  if (opt.join) {
    if (isVisual && opt.cellSizeM > 0) {
      stepStats.joinByCell = {}
      steps.push(
        joinByCell({
          cellSizeM: opt.cellSizeM,
          stats: stepStats.joinByCell,
          // Visual-scene node extras are `{objectId}` provenance and gameplay
          // identity lives in city_semantics.json; they are aggregated onto the
          // batch, not dropped. The collider GLB never takes this path.
          joinNodesWithExtras: opt.joinExtras,
        }),
      )
    } else if (isVisual) {
      steps.push(join())
    }
    // collider/surface/minimap: join() would collapse the nodes that carry the
    // physics extras, so they are left alone deliberately.
  }
  steps.push(prune())
  if (opt.quantize) {
    // POSITION at 14 bits holds ~1 mm over a 12 km² map; normals/UVs at 10–12
    // are indistinguishable. Quantization must be the last geometry step.
    steps.push(quantize({ quantizePosition: 14, quantizeNormal: 10, quantizeTexcoord: 12 }))
  }
  if (opt.compress) {
    steps.push(
      opt.draco
        ? draco({ method: 'edgebreaker', encodeSpeed: 5, decodeSpeed: 5 })
        : meshopt({ encoder: MeshoptEncoder, level: 'high' }),
    )
  }

  await doc.transform(...steps)

  const out = opt.outDir ? pjoin(opt.outDir, basename(file)) : file.replace(/\.glb$/i, '.baked.glb')
  if (opt.outDir && !existsSync(opt.outDir)) mkdirSync(opt.outDir, { recursive: true })
  await io.write(out, doc)

  const outSize = statSync(out).size
  const after = summarize(doc, outSize, { cellSizeM: opt.cellSizeM || 256 })
  const findings = checkBudget(after, { role })

  return { file, out, role, before, after, findings, stepStats, inSize, outSize }
}

/**
 * Cell-size sweep (plan P2: "test 64 / 128 / 256 m and keep the numbers").
 * Runs the merge steps only — no compression — because the question is purely
 * how draw calls trade against culling, and compression costs minutes.
 */
export async function sweepCells(io, file, sizes = [64, 128, 256, 512]) {
  const rows = []
  for (const cellSizeM of sizes) {
    const doc = await io.read(file)
    const stats = {}
    await doc.transform(
      flattenTextureTransform({}),
      dedup(),
      palette({ min: 5 }),
      weld(),
      joinByCell({ cellSizeM, stats, joinNodesWithExtras: true }),
      prune(),
    )
    const s = summarize(doc, null, { cellSizeM })
    rows.push({
      cellSizeM,
      cells: s.occupiedCells,
      fileDrawCalls: s.drawCalls,
      visibleDrawCalls: s.visibleDrawCalls,
      visibleTriangles: s.visibleTriangles,
      windowCells: s.viewWindowCells,
      batches: stats.joined,
      unjoined: stats.primsAfter - stats.joined,
    })
  }
  return rows
}

async function main() {
  const { files: argFiles, opt } = parseArgs(process.argv.slice(2))
  const files = (argFiles.length ? argFiles : DEFAULTS).filter((f) => existsSync(f))
  if (!files.length) {
    console.error('No GLB files found. Pass paths or run in a folder with city_*.glb.')
    process.exit(1)
  }

  const io = await makeIO()

  if (opt.sweep) {
    for (const file of files.filter((f) => roleOf(f) === 'scene')) {
      console.log(`\nCell-size sweep — ${basename(file)}   (merge steps only, no compression)`)
      console.log('  cell(m)   cells   file draws   visible draws   visible tris   window   batches   unjoined')
      for (const r of await sweepCells(io, file)) {
        console.log(
          `  ${String(r.cellSizeM).padStart(7)}   ${String(r.cells).padStart(5)}   ` +
            `${String(r.fileDrawCalls).padStart(10)}   ${String(r.visibleDrawCalls).padStart(13)}   ` +
            `${r.visibleTriangles.toLocaleString().padStart(12)}   ` +
            `${String(`${r.windowCells}²`).padStart(6)}   ${String(r.batches).padStart(7)}   ${String(r.unjoined).padStart(8)}`,
        )
      }
      console.log(
        '  The trade-off: bigger cells cut draw calls but submit more triangles the camera\n' +
          '  cannot see (coarser culling). Pick the smallest cell that fits the draw-call\n' +
          '  budget, since triangles are cheap on this geometry and draw calls are not.',
      )
    }
    return
  }

  const results = []
  let totalIn = 0
  let totalOut = 0

  for (const file of files) {
    const r = await bakeOne(io, file, opt)
    results.push(r)
    totalIn += r.inSize
    totalOut += r.outSize

    console.log(`\n${'='.repeat(78)}`)
    console.log(formatSummary(`${basename(file)}  BEFORE  [${r.role}]`, r.before))
    console.log(formatSummary(`${basename(r.out)}  AFTER`, r.after))
    const d = (a, b) => (b === 0 ? '—' : `${(a / b).toFixed(1)}×`)
    console.log(
      `  Δ  draw calls ${d(r.before.drawCalls, r.after.drawCalls)}   ` +
        `materials ${d(r.before.materials, r.after.materials)}   ` +
        `verts ${d(r.before.vertices, r.after.vertices)}   ` +
        `bytes ${d(r.inSize, r.outSize)}   (${fmtMB(r.inSize)} → ${fmtMB(r.outSize)})`,
    )
    if (r.stepStats.flatten?.flattened != null) {
      const f = r.stepStats.flatten
      console.log(
        `     flatten: ${f.flattened} material transform(s) → ${f.accessorsRewritten} UV accessor(s)` +
          (f.refused ? `; REFUSED ${f.refused} (${Object.entries(f.reasons).map(([k, v]) => `${k}×${v}`).join(', ')})` : ''),
      )
    }
    if (r.stepStats.joinByCell?.cells != null) {
      const j = r.stepStats.joinByCell
      console.log(
        `     joinByCell: ${j.cells} cell(s) @ ${j.cellSizeM} m, ${j.primsBefore} → ${j.primsAfter} primitive(s) ` +
          `in ${j.joined} batch(es)` +
          (j.skipped ? `; SKIPPED ${j.skipped} (extras/instanced/non-triangle)` : '') +
          (j.extrasAggregated ? `; ${j.extrasAggregated} objectId(s) preserved as mergedFrom` : ''),
      )
    }
    for (const f of r.findings) console.log(`  ${f.level} ${f.code}: ${f.message}`)
    if (!r.findings.length) console.log('  BUDGET: clean')
    console.log(`  → ${r.out}`)
  }

  console.log(`\n${'='.repeat(78)}`)
  console.log(`Total: ${fmtMB(totalIn)} → ${fmtMB(totalOut)}  (${(totalIn / totalOut).toFixed(1)}× smaller)`)
  const fails = results.flatMap((r) => r.findings.filter((f) => f.level === 'FAIL'))
  if (fails.length) console.log(`${fails.length} budget FAIL(s) — see docs/dart-racer-optimization-plan.md §2`)
  if (!results.some((r) => r.after.basisu)) {
    console.log('Next: KTX2/Basis textures — `node tools/ktx2-encode.mjs <file.glb>` (needs toktx).')
  }

  if (opt.json) {
    writeFileSync(
      opt.json,
      JSON.stringify(
        results.map(({ file, out, role, before, after, findings, stepStats }) => ({
          file, out, role, before, after, findings, stepStats,
        })),
        null,
        2,
      ),
    )
    console.log(`Report → ${opt.json}`)
  }

  if (opt.strict && fails.length) process.exit(1)
}

// Only run the CLI when invoked directly, so tests can import bakeOne/parseArgs.
if (import.meta.url === `file://${process.argv[1]}` || process.argv[1]?.endsWith('bake-glb.mjs')) {
  main().catch((e) => {
    console.error('Bake failed:', e)
    process.exit(1)
  })
}

export { parseArgs, roleOf, makeIO }
