#!/usr/bin/env node
// KTX2/Basis texture supercompression — workstream W3 of
// docs/dart-racer-optimization-plan.md.
//
// WHY THIS IS NOT OPTIONAL
// ------------------------
// PNG and JPEG decompress to full RGBA on the GPU. File size hides this
// completely: the Blender bake path ships a ~60 MB GLB that resides as ~1.1 GB
// of texture VRAM (§1.3 — ~70 materials × ~3 maps, most at 1024², facades at
// 2048², 4 bytes/px × 4/3 for mips). Desktop browsers thrash well below that and
// mobile has 256–512 MB in total. That is a 20 FPS scene no matter where the
// camera points, and no amount of draw-call work fixes it.
//
// KTX2/Basis stays compressed on the GPU: ETC1S ≈ 0.5 B/px, UASTC ≈ 1 B/px.
// Same textures land at ~60–100 MB instead of ~1.1 GB.
//
// CODEC POLICY
// ------------
// Read from the bundle's own textures_manifest.json where present (it already
// declares `ETC1S (sRGB)` for albedo and `UASTC (linear, RG)` for normals), else
// derived from the glTF slot. Two rules are load-bearing:
//
//   1. NORMAL / metallicRoughness / occlusion → UASTC. ETC1S ringing shows up as
//      roughness banding and visible facets in a normal map.
//   2. Anything with alphaMode MASK → UASTC, never ETC1S. ETC1S encodes alpha in
//      a separate coarse slice and a thin grass-blade mask dissolves into noise.
//      This is cause C10 in docs/dart-racer-render-fidelity-plan.md and the
//      single most likely way to make foliage look WORSE by compressing it.
//
// PER-ROLE RESOLUTION CEILINGS (§W3.2)
// ------------------------------------
// bakelib derives resolution from texel density alone, so a 5.2 × 6.4 m facade
// tile lands at 2048² ≈ 320 px/m. At 60 km/h nobody resolves that. Ceilings are
// applied before encoding, where they are cheap.
//
// Usage:
//   node tools/ktx2-encode.mjs city_scene.glb
//   node tools/ktx2-encode.mjs city_scene.glb --out dist/ --manifest textures_manifest.json
//   node tools/ktx2-encode.mjs city_scene.glb --max-facade 1024 --max-prop 512
//   node tools/ktx2-encode.mjs --check          # report what would happen, encode nothing
//
// Requires `toktx` (from KTX-Software) on PATH. Without it the script reports
// exactly what is missing and exits non-zero rather than silently shipping PNGs.

import { NodeIO } from '@gltf-transform/core'
import { ALL_EXTENSIONS, KHRTextureBasisu } from '@gltf-transform/extensions'
import { listTextureSlots } from '@gltf-transform/functions'
import { execFileSync, spawnSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { basename, join as pjoin } from 'node:path'
import { tmpdir } from 'node:os'

/** Slots whose data is read numerically, not perceptually → UASTC. */
const DATA_SLOTS = new Set(['normalTexture', 'metallicRoughnessTexture', 'occlusionTexture'])

/** Resolution ceilings by role. Keys are matched against the texture name. */
export const DEFAULT_CEILINGS = {
  facade: 1024, // building walls, roofs, curtain wall, storefront
  road: 1024, // asphalt, markings, kerb, sidewalk, paver
  ground: 1024, // grass, terrain, water, forest floor
  prop: 512, // bark, leaves, metal, wood, signage
  decal: 256, // manhole, patch, seam, scuff
  default: 1024,
}

const ROLE_PATTERNS = [
  [/facade|wall|roof|curtain|storefront|shop_|riser|awning|signboard|building/i, 'facade'],
  [/asphalt|marking|curb|kerb|sidewalk|paver|concrete|junction/i, 'road'],
  [/grass|terrain|water|forest|sand|gravel|stone|leaf|leaves/i, 'ground'],
  [/manhole|patch|seam|scuff|tar_|decal|gully/i, 'decal'],
  [/bark|wood|metal|glass|poster|light/i, 'prop'],
]

export function roleOfTexture(name = '') {
  for (const [re, role] of ROLE_PATTERNS) if (re.test(name)) return role
  return 'default'
}

/**
 * Codec decision for one texture. `slots` are glTF slot names, `alphaModes` the
 * alphaMode of every material using it.
 */
export function codecFor(name, slots, alphaModes, manifestEntry = null) {
  if (manifestEntry?.ktx2Codec) {
    if (/UASTC/i.test(manifestEntry.ktx2Codec)) return { codec: 'uastc', why: 'manifest' }
    // A manifest that says ETC1S is still overruled by the alpha rule below.
    if (!alphaModes.includes('MASK')) return { codec: 'etc1s', why: 'manifest' }
  }
  if (slots.some((s) => DATA_SLOTS.has(s))) {
    return { codec: 'uastc', why: 'data channel (ETC1S ringing reads as banding/facets)' }
  }
  if (alphaModes.includes('MASK')) {
    return { codec: 'uastc', why: 'alphaMode MASK (ETC1S alpha slice dissolves thin masks — C10)' }
  }
  if (alphaModes.includes('BLEND')) {
    return { codec: 'uastc', why: 'alphaMode BLEND (alpha precision)' }
  }
  return { codec: 'etc1s', why: 'opaque colour' }
}

export function hasToktx() {
  const r = spawnSync('toktx', ['--version'], { encoding: 'utf8' })
  return !r.error && r.status === 0
}

function parseArgs(argv) {
  const files = []
  const opt = { outDir: null, manifest: null, check: false, ceilings: { ...DEFAULT_CEILINGS }, quality: 255 }
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (a === '--out') opt.outDir = argv[++i]
    else if (a === '--manifest') opt.manifest = argv[++i]
    else if (a === '--check') opt.check = true
    else if (a === '--quality') opt.quality = Number(argv[++i])
    else if (a.startsWith('--max-')) {
      const role = a.slice(6)
      const v = Number(argv[++i])
      if (!(role in opt.ceilings)) throw new Error(`unknown role ${role} (have ${Object.keys(opt.ceilings)})`)
      opt.ceilings[role] = v
    } else if (a.startsWith('--')) throw new Error(`unknown flag ${a}`)
    else files.push(a)
  }
  return { files, opt }
}

function loadManifest(path) {
  if (!path || !existsSync(path)) return new Map()
  try {
    const doc = JSON.parse(readFileSync(path, 'utf8'))
    return new Map((doc.textures || []).map((t) => [t.name, t]))
  } catch {
    return new Map()
  }
}

/** Nearest power of two at or below `cap`, preserving aspect. */
function capSize(size, cap) {
  if (!size) return null
  const [w, h] = size
  const longest = Math.max(w, h)
  if (longest <= cap) return null
  const scale = cap / longest
  return [Math.max(1, Math.round(w * scale)), Math.max(1, Math.round(h * scale))]
}

async function encodeOne(io, file, opt) {
  const doc = await io.read(file)
  const root = doc.getRoot()
  const manifest = loadManifest(opt.manifest)

  // Map texture → the alphaModes of every material referencing it, so the MASK
  // rule can fire even when one texture is shared by opaque and masked materials.
  const alphaByTexture = new Map()
  for (const material of root.listMaterials()) {
    const mode = material.getAlphaMode()
    for (const getter of [
      'getBaseColorTexture',
      'getNormalTexture',
      'getMetallicRoughnessTexture',
      'getOcclusionTexture',
      'getEmissiveTexture',
    ]) {
      const tex = material[getter]?.()
      if (!tex) continue
      const list = alphaByTexture.get(tex) || []
      list.push(mode)
      alphaByTexture.set(tex, list)
    }
  }

  const plan = []
  for (const tex of root.listTextures()) {
    const name = tex.getName() || `texture_${plan.length}`
    const mime = tex.getMimeType()
    const size = tex.getSize()
    const slots = listTextureSlots(tex)
    const alphaModes = alphaByTexture.get(tex) || ['OPAQUE']
    const role = roleOfTexture(name)
    const decision = codecFor(name, slots, alphaModes, manifest.get(name))
    const resize = capSize(size, opt.ceilings[role] ?? opt.ceilings.default)
    plan.push({ tex, name, mime, size, slots, alphaModes, role, ...decision, resize, bytes: tex.getImage()?.byteLength ?? 0 })
  }

  return { doc, plan }
}

function reportPlan(file, plan) {
  console.log(`\n${basename(file)} — ${plan.length} texture(s)`)
  console.log('  name                          size        role     codec   resize      why')
  for (const p of plan) {
    console.log(
      `  ${(p.name || '-').slice(0, 28).padEnd(28)}  ${(p.size ? `${p.size[0]}×${p.size[1]}` : '?').padEnd(10)}  ` +
        `${p.role.padEnd(7)}  ${p.codec.padEnd(6)}  ${(p.resize ? `→${p.resize[0]}×${p.resize[1]}` : '-').padEnd(10)}  ${p.why}`,
    )
  }
  const etc1s = plan.filter((p) => p.codec === 'etc1s').length
  const uastc = plan.length - etc1s
  // Same accounting as tools/glb/stats.mjs so the two agree.
  const before = plan.reduce((a, p) => a + (p.size ? p.size[0] * p.size[1] * 4 * (4 / 3) : 0), 0)
  const after = plan.reduce((a, p) => {
    const s = p.resize || p.size
    if (!s) return a
    return a + s[0] * s[1] * (p.codec === 'etc1s' ? 0.5 : 1) * (4 / 3)
  }, 0)
  console.log(
    `  → ${etc1s} ETC1S + ${uastc} UASTC;  texture VRAM ~${(before / 1e6).toFixed(0)} MB → ~${(after / 1e6).toFixed(0)} MB ` +
      `(${before > 0 ? (before / after).toFixed(1) : '—'}× less)`,
  )
}

async function main() {
  const { files, opt } = parseArgs(process.argv.slice(2))
  const targets = files.filter((f) => existsSync(f))
  if (!targets.length) {
    console.error('Usage: node tools/ktx2-encode.mjs <file.glb> [--out dir] [--manifest textures_manifest.json] [--check]')
    process.exit(1)
  }

  const io = new NodeIO().registerExtensions(ALL_EXTENSIONS)
  const available = hasToktx()

  for (const file of targets) {
    const { doc, plan } = await encodeOne(io, file, opt)
    reportPlan(file, plan)

    if (opt.check) continue
    if (!available) {
      console.error(
        '\n`toktx` not found on PATH — cannot encode.\n' +
          '  Install KTX-Software: https://github.com/KhronosGroup/KTX-Software/releases\n' +
          '  (winget install KhronosGroup.KTXSoftware  ·  brew install ktx  ·  apt install ktx-tools)\n' +
          '  Re-run with --check to see the plan without encoding.',
      )
      process.exit(2)
    }

    const tmp = mkdtempSync(pjoin(tmpdir(), 'cb-ktx2-'))
    let encoded = 0
    let failed = 0
    try {
      doc.createExtension(KHRTextureBasisu).setRequired(true)
      for (const p of plan) {
        const image = p.tex.getImage()
        if (!image) continue
        const ext = p.mime === 'image/png' ? 'png' : p.mime === 'image/jpeg' ? 'jpg' : null
        if (!ext) {
          console.warn(`  skip ${p.name}: unsupported source mime ${p.mime}`)
          failed++
          continue
        }
        const src = pjoin(tmp, `${encoded}_${p.name.replace(/[^\w.-]/g, '_')}.${ext}`)
        const dst = src.replace(/\.[^.]+$/, '.ktx2')
        writeFileSync(src, Buffer.from(image))

        // --genmipmap: mip chains are what make a distant facade stop shimmering
        // (fidelity C7). --assign_oetf/--convert_oetf keep sRGB vs linear honest.
        const linear = DATA_SLOTS.has(p.slots[0]) || p.slots.some((s) => DATA_SLOTS.has(s))
        const args = ['--t2', '--genmipmap', '--assign_oetf', linear ? 'linear' : 'srgb']
        if (p.resize) args.push('--resize', `${p.resize[0]}x${p.resize[1]}`)
        if (p.codec === 'uastc') args.push('--uastc', '2', '--uastc_rdo_l', '1.0', '--zcmp', '18')
        else args.push('--bcmp', '--qlevel', '255', '--clevel', '4')
        args.push(dst, src)

        try {
          execFileSync('toktx', args, { stdio: 'pipe' })
          p.tex.setImage(new Uint8Array(readFileSync(dst))).setMimeType('image/ktx2')
          encoded++
        } catch (e) {
          console.warn(`  FAILED ${p.name} (${p.codec}): ${String(e.stderr || e.message).trim().slice(0, 160)}`)
          failed++
        }
      }

      const out = opt.outDir ? pjoin(opt.outDir, basename(file)) : file.replace(/\.glb$/i, '.ktx2.glb')
      if (opt.outDir && !existsSync(opt.outDir)) mkdirSync(opt.outDir, { recursive: true })
      await io.write(out, doc)
      const inMB = statSync(file).size / 1e6
      const outMB = statSync(out).size / 1e6
      console.log(
        `  encoded ${encoded}/${plan.length}${failed ? `, ${failed} failed` : ''}   ` +
          `${inMB.toFixed(2)} MB → ${outMB.toFixed(2)} MB   → ${out}`,
      )
      if (failed) process.exitCode = 1
    } finally {
      rmSync(tmp, { recursive: true, force: true })
    }
  }

  console.log('\nRun `npm run bake` AFTER this step so compression sees the final textures.')
}

if (process.argv[1]?.endsWith('ktx2-encode.mjs')) {
  main().catch((e) => {
    console.error('KTX2 encode failed:', e)
    process.exit(1)
  })
}

export { parseArgs, capSize, encodeOne }
