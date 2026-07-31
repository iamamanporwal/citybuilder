// Flatten KHR_texture_transform into TEXCOORD_n — the keystone optimization.
//
// WHY THIS EXISTS
// ---------------
// Every UV in this pipeline is in METRES (road sweeps: u = lateral metres from
// the centerline; walls: u = metres along the loop, v = metres up; ground:
// planar world metres). A baked material tile of T×T metres is therefore
// addressed by a Mapping node scaled 1/T, which the exporters emit as a
// per-object KHR_texture_transform.
//
// That makes the tiling scale a property of the OBJECT, not of the LOOK, so
// every object needs its own material and nothing can be merged. Measured on
// the Prague sample (docs/dart-racer-optimization-plan.md §1.1):
//
//     4702 primitives · 2382 materials · 42 unique images · 821k triangles
//     99% of draw calls carry a median of 20 triangles each
//     ≈47 ms/frame of draw submission ≈ 21 FPS
//
// Pre-multiplying the transform into the UV accessor removes the difference
// entirely: uv' = uv * scale + offset, then delete the extension. UVs then run
// outside [0,1], which is exactly what REPEAT wrapping is for. Afterwards
// dedup() collapses the materials, palette() folds the constant-factor ones and
// join() merges the geometry — none of which can fire while the transform is
// still on the texture.
//
// It also removes a whole class of loader-compatibility risk: an engine that
// ignores KHR_texture_transform (or, like three.js, supports only ONE transform
// per material, taken from the base colour slot) renders these facades as a
// single stretched texel. See docs/dart-racer-render-fidelity-plan.md C1/C2.
//
// SAFETY
// ------
// Flattening is refused, per material, when it would change the render:
//   - rotation ≠ 0        — not expressible as a per-vertex scale+offset
//   - wrap ≠ REPEAT       — baked UVs leave [0,1] and would clamp
//   - slots disagree      — base colour and normal would end up differently
//                           scaled against each other
//   - shared UV accessor  — only when it cannot be safely cloned (never: we
//                           clone instead)
// Refusals are counted and reported, never silently applied.

import { KHRTextureTransform } from '@gltf-transform/extensions'
import { listTextureInfoByMaterial } from '@gltf-transform/functions'

const REPEAT = 10497 // GL_REPEAT — glTF's default wrap mode
const EPS = 1e-6

/** Signature of a TextureInfo's UV transform, or null when it has none. */
function xfOf(info) {
  const t = info.getExtension('KHR_texture_transform')
  if (!t) return null
  const s = t.getScale()
  const o = t.getOffset()
  return { su: s[0], sv: s[1], ou: o[0], ov: o[1], rot: t.getRotation(), texCoord: t.getTexCoord() }
}

function isIdentity(x) {
  return (
    Math.abs(x.su - 1) < EPS && Math.abs(x.sv - 1) < EPS && Math.abs(x.ou) < EPS && Math.abs(x.ov) < EPS
  )
}

function same(a, b) {
  return (
    Math.abs(a.su - b.su) < EPS &&
    Math.abs(a.sv - b.sv) < EPS &&
    Math.abs(a.ou - b.ou) < EPS &&
    Math.abs(a.ov - b.ov) < EPS
  )
}

/**
 * Decide what a material's UV set can be flattened by.
 * Returns `{ ok: true, xf, infos }`, `{ ok: true, xf: null }` (nothing to do),
 * or `{ ok: false, reason }`.
 */
export function planMaterial(material) {
  const infos = listTextureInfoByMaterial(material)
  if (infos.length === 0) return { ok: true, xf: null, infos: [] }

  const transforms = []
  for (const info of infos) {
    const xf = xfOf(info)
    // A slot with no transform behaves as identity; flattening the others would
    // desynchronise it from them, so it participates in the agreement check.
    transforms.push({ info, xf: xf ?? { su: 1, sv: 1, ou: 0, ov: 0, rot: 0, texCoord: info.getTexCoord() } })
  }

  const withXf = transforms.filter((t) => xfOf(t.info) !== null)
  if (withXf.length === 0) return { ok: true, xf: null, infos: [] }

  // All slots must address the same UV set — otherwise "the material's UVs" is
  // not one thing and there is nothing single to bake into.
  const texCoords = new Set(transforms.map((t) => t.info.getTexCoord()))
  if (texCoords.size > 1) return { ok: false, reason: 'multi-texcoord' }

  const first = transforms[0].xf
  for (const { xf } of transforms) {
    if (!same(first, xf)) return { ok: false, reason: 'slot-mismatch' }
  }

  // Wrap and rotation only matter because baking pushes UVs outside [0,1]. An
  // identity transform does not, so a CLAMP_TO_EDGE decal is safe to strip and
  // must not be refused — checking these first needlessly kept such materials
  // unique and unmergeable.
  if (!isIdentity(first)) {
    for (const { info, xf } of transforms) {
      if (Math.abs(xf.rot) > EPS) return { ok: false, reason: 'rotation' }
      if (info.getWrapS() !== REPEAT || info.getWrapT() !== REPEAT) return { ok: false, reason: 'wrap' }
    }
  }
  // An identity transform needs no UV rewrite, but the extension must still go:
  // a material that declares `scale [1,1]` will not dedup against an otherwise
  // identical material that declares nothing, so leaving it in place silently
  // blocks the material collapse this whole step exists to enable.
  if (isIdentity(first)) {
    return { ok: true, xf: null, stripOnly: true, infos: transforms.map((t) => t.info) }
  }
  return { ok: true, xf: first, texCoord: transforms[0].info.getTexCoord(), infos: transforms.map((t) => t.info) }
}

/** uv' = uv * scale + offset, written as a fresh float32 accessor. */
function bakeAccessor(doc, accessor, xf) {
  const count = accessor.getCount()
  const out = new Float32Array(count * 2)
  const el = [0, 0]
  for (let i = 0; i < count; i++) {
    accessor.getElement(i, el)
    out[i * 2] = el[0] * xf.su + xf.ou
    out[i * 2 + 1] = el[1] * xf.sv + xf.ov
  }
  return doc
    .createAccessor(accessor.getName() ? `${accessor.getName()}_flat` : 'uv_flat')
    .setType('VEC2')
    .setArray(out)
    .setBuffer(accessor.getBuffer() || doc.getRoot().listBuffers()[0])
}

/**
 * gltf-transform transform. Returns via `stats` (optional out-param object):
 *   { materials, flattened, refused, reasons: {...}, accessorsRewritten }
 */
export function flattenTextureTransform(options = {}) {
  const stats = options.stats || {}

  return (doc) => {
    const logger = doc.getLogger()
    const root = doc.getRoot()

    const plans = new Map() // material -> plan needing a UV rewrite
    const stripOnly = [] // materials whose transform is identity: strip, no rewrite
    const reasons = {}
    let refused = 0
    for (const material of root.listMaterials()) {
      const plan = planMaterial(material)
      if (!plan.ok) {
        refused++
        reasons[plan.reason] = (reasons[plan.reason] || 0) + 1
        continue
      }
      if (plan.xf) plans.set(material, plan)
      else if (plan.stripOnly) stripOnly.push(plan)
    }

    // Rewrite UVs per primitive. An accessor shared by primitives that need
    // different transforms must not be rewritten twice, so each (accessor,
    // transform) pair gets its own baked accessor and primitives are pointed at
    // the right one.
    const baked = new Map() // `${accessorId}|${su},${sv},${ou},${ov}` -> Accessor
    let accessorsRewritten = 0
    let primsRewritten = 0

    for (const mesh of root.listMeshes()) {
      for (const prim of mesh.listPrimitives()) {
        const material = prim.getMaterial()
        if (!material) continue
        const plan = plans.get(material)
        if (!plan) continue
        const semantic = `TEXCOORD_${plan.texCoord ?? 0}`
        const uv = prim.getAttribute(semantic)
        if (!uv) {
          logger.warn(`flattenTextureTransform: ${material.getName() || 'material'} needs ${semantic}, primitive has none — skipped`)
          continue
        }
        const { su, sv, ou, ov } = plan.xf
        const key = `${accessorId(uv)}|${su},${sv},${ou},${ov}`
        let next = baked.get(key)
        if (!next) {
          next = bakeAccessor(doc, uv, plan.xf)
          baked.set(key, next)
          accessorsRewritten++
        }
        prim.setAttribute(semantic, next)
        primsRewritten++
      }
    }

    // Drop the extension only from the materials we actually baked. Any material
    // we refused keeps its transform and keeps rendering correctly.
    let flattened = 0
    for (const [, plan] of plans) {
      for (const info of plan.infos) {
        if (info.getExtension('KHR_texture_transform')) info.setExtension('KHR_texture_transform', null)
      }
      flattened++
    }
    let stripped = 0
    for (const plan of stripOnly) {
      for (const info of plan.infos) {
        if (info.getExtension('KHR_texture_transform')) {
          info.setExtension('KHR_texture_transform', null)
          stripped++
        }
      }
    }

    // If no TextureInfo carries a transform any more, drop the extension
    // declaration so loaders stop being asked for support they no longer need.
    const remaining = root
      .listMaterials()
      .some((m) => listTextureInfoByMaterial(m).some((i) => i.getExtension('KHR_texture_transform')))
    if (!remaining) {
      for (const ext of root.listExtensionsUsed()) {
        if (ext.extensionName === KHRTextureTransform.EXTENSION_NAME) ext.dispose()
      }
    }

    Object.assign(stats, {
      materials: root.listMaterials().length,
      flattened,
      stripped,
      refused,
      reasons,
      accessorsRewritten,
      primsRewritten,
    })

    logger.info(
      `flattenTextureTransform: baked ${flattened} material transform(s) into ${accessorsRewritten} UV accessor(s) ` +
        `across ${primsRewritten} primitive(s)` +
        (stripped ? `; stripped ${stripped} identity transform(s)` : '') +
        (refused ? `; refused ${refused} (${Object.entries(reasons).map(([k, v]) => `${k}×${v}`).join(', ')})` : ''),
    )
  }
}

// Accessors have no stable public id; identity via a WeakMap counter is enough
// to key the dedup cache within one run.
const IDS = new WeakMap()
let nextId = 1
function accessorId(a) {
  let id = IDS.get(a)
  if (!id) {
    id = nextId++
    IDS.set(a, id)
  }
  return id
}
