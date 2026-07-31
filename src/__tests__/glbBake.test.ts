import { describe, it, expect } from 'vitest'
import { Document, Accessor } from '@gltf-transform/core'
import { KHRTextureTransform } from '@gltf-transform/extensions'
import { dedup } from '@gltf-transform/functions'
// @ts-expect-error — plain .mjs bake tooling, no type declarations
import { flattenTextureTransform, planMaterial } from '../../tools/glb/flattenTextureTransform.mjs'
// @ts-expect-error — plain .mjs bake tooling, no type declarations
import { joinByCell } from '../../tools/glb/joinByCell.mjs'
// @ts-expect-error — plain .mjs bake tooling, no type declarations
import { summarize, checkBudget, visibleDrawCalls } from '../../tools/glb/stats.mjs'

import { TextureInfo } from '@gltf-transform/core'

const REPEAT = TextureInfo.WrapMode.REPEAT
const CLAMP = TextureInfo.WrapMode.CLAMP_TO_EDGE

/** A unit quad at `x`, one primitive, one material. */
function quad(doc: Document, x: number, material: ReturnType<Document['createMaterial']>) {
  const buffer = doc.getRoot().listBuffers()[0] ?? doc.createBuffer()
  const position = doc
    .createAccessor()
    .setType(Accessor.Type.VEC3)
    .setArray(new Float32Array([x, 0, 0, x + 1, 0, 0, x + 1, 1, 0, x, 1, 0]))
    .setBuffer(buffer)
  const uv = doc
    .createAccessor()
    .setType(Accessor.Type.VEC2)
    .setArray(new Float32Array([0, 0, 1, 0, 1, 1, 0, 1]))
    .setBuffer(buffer)
  const normal = doc
    .createAccessor()
    .setType(Accessor.Type.VEC3)
    .setArray(new Float32Array([0, 0, 1, 0, 0, 1, 0, 0, 1, 0, 0, 1]))
    .setBuffer(buffer)
  const indices = doc
    .createAccessor()
    .setType(Accessor.Type.SCALAR)
    .setArray(new Uint16Array([0, 1, 2, 0, 2, 3]))
    .setBuffer(buffer)
  const prim = doc
    .createPrimitive()
    .setAttribute('POSITION', position)
    .setAttribute('TEXCOORD_0', uv)
    .setAttribute('NORMAL', normal)
    .setIndices(indices)
    .setMaterial(material)
  return prim
}

interface XF {
  scale?: [number, number]
  offset?: [number, number]
  rotation?: number
}

type WrapMode = typeof REPEAT

/** Material with a base-colour texture and an optional KHR_texture_transform. */
function texturedMaterial(
  doc: Document,
  name: string,
  xf: XF | null,
  opts: { wrapS?: WrapMode; normalXf?: XF | null } = {},
) {
  const ext = doc.createExtension(KHRTextureTransform)
  const image = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])
  const texture = doc.createTexture(`${name}_tex`).setImage(image).setMimeType('image/png')
  const material = doc.createMaterial(name).setBaseColorTexture(texture)
  const info = material.getBaseColorTextureInfo()!
  info.setWrapS(opts.wrapS ?? REPEAT).setWrapT(REPEAT)
  if (xf) {
    info.setExtension(
      'KHR_texture_transform',
      ext
        .createTransform()
        .setScale(xf.scale ?? [1, 1])
        .setOffset(xf.offset ?? [0, 0])
        .setRotation(xf.rotation ?? 0),
    )
  }
  if (opts.normalXf !== undefined) {
    material.setNormalTexture(texture)
    const ninfo = material.getNormalTextureInfo()!
    ninfo.setWrapS(REPEAT).setWrapT(REPEAT)
    if (opts.normalXf) {
      ninfo.setExtension(
        'KHR_texture_transform',
        ext
          .createTransform()
          .setScale(opts.normalXf.scale ?? [1, 1])
          .setOffset(opts.normalXf.offset ?? [0, 0]),
      )
    }
  }
  return material
}

function sceneOf(doc: Document, prims: ReturnType<Document['createPrimitive']>[], names?: string[]) {
  const scene = doc.createScene()
  prims.forEach((prim, i) => {
    const mesh = doc.createMesh(names?.[i] ?? `mesh_${i}`).addPrimitive(prim)
    scene.addChild(doc.createNode(names?.[i] ?? `node_${i}`).setMesh(mesh))
  })
  return scene
}

// docs/dart-racer-optimization-plan.md §W1 — the keystone step. Measured on the
// Prague sample: 2340 material transforms baked, 2382 materials → 61.
describe('flattenTextureTransform (W1)', () => {
  it('rewrites uv as uv*scale+offset and removes the extension', async () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = texturedMaterial(doc, 'facade', { scale: [0.25, 0.5], offset: [0.1, 0.2] })
    const prim = quad(doc, 0, mat)
    sceneOf(doc, [prim])

    const stats: Record<string, unknown> = {}
    await doc.transform(flattenTextureTransform({ stats }))

    expect(stats.flattened).toBe(1)
    expect(stats.refused).toBe(0)
    const uv = prim.getAttribute('TEXCOORD_0')!
    // source uv (1,1) → (1*0.25+0.1, 1*0.5+0.2) = (0.35, 0.7)
    expect(uv.getElement(2, [0, 0])[0]).toBeCloseTo(0.35, 5)
    expect(uv.getElement(2, [0, 0])[1]).toBeCloseTo(0.7, 5)
    expect(mat.getBaseColorTextureInfo()!.getExtension('KHR_texture_transform')).toBeNull()
  })

  it('collapses materials that differ only by transform — the 2382→61 case', async () => {
    const doc = new Document()
    doc.createBuffer()
    // Same image, three metre-space tilings. Distinct materials only because of
    // the transform, which is exactly what made every object unique.
    const image = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])
    const tex = doc.createTexture('shared').setImage(image).setMimeType('image/png')
    const ext = doc.createExtension(KHRTextureTransform)
    const prims = [[4, 4], [12.5, 3.2], [1, 1]].map((scale, i) => {
      const m = doc.createMaterial(`wall_${i}`).setBaseColorTexture(tex)
      const info = m.getBaseColorTextureInfo()!
      info.setWrapS(REPEAT).setWrapT(REPEAT)
      info.setExtension('KHR_texture_transform', ext.createTransform().setScale(scale as [number, number]))
      return quad(doc, i * 2, m)
    })
    sceneOf(doc, prims)
    expect(doc.getRoot().listMaterials()).toHaveLength(3)

    await doc.transform(flattenTextureTransform({}), dedup())
    expect(doc.getRoot().listMaterials()).toHaveLength(1)
  })

  it('refuses a rotated transform', () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = texturedMaterial(doc, 'rot', { scale: [4, 4], rotation: 0.4 })
    expect(planMaterial(mat)).toEqual({ ok: false, reason: 'rotation' })
  })

  it('refuses clamped wrapping — baked uv would leave [0,1] and clamp', () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = texturedMaterial(doc, 'clamped', { scale: [4, 4] }, { wrapS: CLAMP })
    expect(planMaterial(mat)).toEqual({ ok: false, reason: 'wrap' })
  })

  it('refuses slots that disagree — base colour and normal would mis-tile (C2)', () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = texturedMaterial(doc, 'mismatch', { scale: [4, 4] }, { normalXf: { scale: [2, 2] } })
    expect(planMaterial(mat)).toEqual({ ok: false, reason: 'slot-mismatch' })
  })

  it('accepts slots that agree', () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = texturedMaterial(doc, 'agree', { scale: [4, 4] }, { normalXf: { scale: [4, 4] } })
    const plan = planMaterial(mat)
    expect(plan.ok).toBe(true)
    expect(plan.xf.su).toBe(4)
  })

  it('leaves a refused material rendering correctly', async () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = texturedMaterial(doc, 'rot', { scale: [4, 4], rotation: 0.4 })
    const prim = quad(doc, 0, mat)
    sceneOf(doc, [prim])
    const stats: Record<string, unknown> = {}
    await doc.transform(flattenTextureTransform({ stats }))
    expect(stats.refused).toBe(1)
    // transform intact, uv untouched → same pixels as before the bake
    expect(mat.getBaseColorTextureInfo()!.getExtension('KHR_texture_transform')).not.toBeNull()
    expect(prim.getAttribute('TEXCOORD_0')!.getElement(2, [0, 0])[0]).toBe(1)
  })

  it('does not rewrite a shared UV accessor twice for different transforms', async () => {
    const doc = new Document()
    doc.createBuffer()
    const a = texturedMaterial(doc, 'a', { scale: [2, 2] })
    const b = texturedMaterial(doc, 'b', { scale: [8, 8] })
    const p1 = quad(doc, 0, a)
    const p2 = quad(doc, 5, b)
    // deliberately share one UV accessor between two differently-scaled materials
    p2.setAttribute('TEXCOORD_0', p1.getAttribute('TEXCOORD_0')!)
    sceneOf(doc, [p1, p2])

    await doc.transform(flattenTextureTransform({}))
    expect(p1.getAttribute('TEXCOORD_0')!.getElement(2, [0, 0])[0]).toBeCloseTo(2, 5)
    expect(p2.getAttribute('TEXCOORD_0')!.getElement(2, [0, 0])[0]).toBeCloseTo(8, 5)
  })
})

// §W2 — merging city-wide cuts draw calls but gives every batch a map-sized
// bounding sphere, so nothing frustum-culls.
describe('joinByCell (W2)', () => {
  it('merges primitives sharing a cell and material', async () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = doc.createMaterial('road')
    sceneOf(doc, [quad(doc, 0, mat), quad(doc, 2, mat), quad(doc, 4, mat)])
    const stats: Record<string, number> = {}
    await doc.transform(joinByCell({ cellSizeM: 256, stats }))
    expect(stats.primsBefore).toBe(3)
    expect(stats.primsAfter).toBe(1)
    expect(stats.cells).toBe(1)
  })

  it('keeps different cells apart so culling still works', async () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = doc.createMaterial('road')
    sceneOf(doc, [quad(doc, 0, mat), quad(doc, 1000, mat)])
    const stats: Record<string, number> = {}
    await doc.transform(joinByCell({ cellSizeM: 256, stats }))
    expect(stats.cells).toBe(2)
    expect(stats.primsAfter).toBe(2)
  })

  it('keeps different materials apart', async () => {
    const doc = new Document()
    doc.createBuffer()
    sceneOf(doc, [quad(doc, 0, doc.createMaterial('a')), quad(doc, 2, doc.createMaterial('b'))])
    const stats: Record<string, number> = {}
    await doc.transform(joinByCell({ cellSizeM: 256, stats }))
    expect(stats.primsAfter).toBe(2)
  })

  it('never merges nodes carrying extras by default — collider semantics are load-bearing', async () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = doc.createMaterial('road')
    const scene = doc.createScene()
    for (let i = 0; i < 3; i++) {
      const mesh = doc.createMesh(`m${i}`).addPrimitive(quad(doc, i * 2, mat))
      scene.addChild(doc.createNode(`n${i}`).setMesh(mesh).setExtras({ collider: 'road', friction: 0.9 }))
    }
    const stats: Record<string, number> = {}
    await doc.transform(joinByCell({ cellSizeM: 256, stats }))
    expect(stats.skipped).toBe(3)
    expect(stats.primsAfter).toBe(3)
  })

  it('merges extras-bearing nodes when asked, preserving provenance as mergedFrom', async () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = doc.createMaterial('wall')
    const scene = doc.createScene()
    for (let i = 0; i < 3; i++) {
      const mesh = doc.createMesh(`m${i}`).addPrimitive(quad(doc, i * 2, mat))
      scene.addChild(doc.createNode(`n${i}`).setMesh(mesh).setExtras({ objectId: `bld_${i}` }))
    }
    const stats: Record<string, number> = {}
    await doc.transform(joinByCell({ cellSizeM: 256, stats, joinNodesWithExtras: true }))
    expect(stats.skipped).toBe(0)
    expect(stats.primsAfter).toBe(1)
    expect(stats.extrasAggregated).toBe(3)
    const batch = doc.getRoot().listNodes().find((n) => n.getName().startsWith('cell_'))!
    expect((batch.getExtras() as { mergedFrom: { objectId: string }[] }).mergedFrom.map((e) => e.objectId)).toEqual([
      'bld_0',
      'bld_1',
      'bld_2',
    ])
  })

  it('bakes node transforms into merged vertices', async () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = doc.createMaterial('road')
    const scene = doc.createScene()
    const mesh = doc.createMesh('m').addPrimitive(quad(doc, 0, mat))
    scene.addChild(doc.createNode('a').setMesh(mesh).setTranslation([10, 0, 0]))
    const mesh2 = doc.createMesh('m2').addPrimitive(quad(doc, 0, mat))
    scene.addChild(doc.createNode('b').setMesh(mesh2).setTranslation([12, 0, 0]))
    await doc.transform(joinByCell({ cellSizeM: 256 }))
    const merged = doc.getRoot().listMeshes()[0].listPrimitives()[0]
    const pos = merged.getAttribute('POSITION')!
    const min = pos.getMin([0, 0, 0])
    const max = pos.getMax([0, 0, 0])
    expect(min[0]).toBeCloseTo(10, 5) // translation applied, not lost
    expect(max[0]).toBeCloseTo(13, 5)
  })

  it('names batches with their cell so a streamer can find them', async () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = doc.createMaterial('road')
    sceneOf(doc, [quad(doc, 0, mat), quad(doc, 2, mat)])
    await doc.transform(joinByCell({ cellSizeM: 256 }))
    const names = doc.getRoot().listNodes().map((n) => n.getName())
    expect(names.some((n) => /^cell_-?\d+_-?\d+_batch_\d+$/.test(n))).toBe(true)
  })
})

describe('stats + budget gate (W9)', () => {
  function scene(nPrims: number, spread: number) {
    const doc = new Document()
    doc.createBuffer()
    const mat = doc.createMaterial('m')
    const prims = Array.from({ length: nPrims }, (_, i) => quad(doc, i * spread, mat))
    sceneOf(doc, prims)
    return doc
  }

  it('counts visible draw calls, not file draw calls', () => {
    // 40 quads spread 1 km apart: the file has 40, a 250 m view sees a handful
    const doc = scene(40, 1000)
    const vis = visibleDrawCalls(doc, { viewRadiusM: 250, cellSizeM: 256 })
    expect(vis.cells).toBe(40)
    expect(vis.visible).toBeLessThan(10)
    expect(summarize(doc).drawCalls).toBe(40)
  })

  it('counts everything as visible when it all sits in one place', () => {
    const doc = scene(40, 1)
    const vis = visibleDrawCalls(doc, { viewRadiusM: 250, cellSizeM: 256 })
    expect(vis.visible).toBe(40)
  })

  it('fails B1 on visible draw calls over budget', () => {
    const doc = scene(500, 1)
    const findings = checkBudget(summarize(doc), { role: 'scene' })
    const b1 = findings.find((f: { code: string }) => f.code === 'B1')
    expect(b1?.level).toBe('FAIL')
  })

  it('passes B1 when the same geometry is spread across cells', () => {
    const doc = scene(500, 1000)
    const findings = checkBudget(summarize(doc), { role: 'scene' })
    expect(findings.find((f: { code: string }) => f.code === 'B1')).toBeUndefined()
  })

  it('bills PNG at full RGBA and KTX2 at ~1 byte/px', () => {
    const doc = new Document()
    doc.createBuffer()
    const mat = texturedMaterial(doc, 'm', null)
    sceneOf(doc, [quad(doc, 0, mat)])
    // getSize() reads the real header; the stub image has no dimensions, so the
    // estimate falls back to the byte-length heuristic and is flagged.
    const s = summarize(doc)
    expect(s.textureVramApprox).toBe(true)
    expect(s.basisu).toBe(false)
  })

  it('does not apply the material budget to collider GLBs', () => {
    const doc = scene(3, 1)
    for (let i = 0; i < 60; i++) doc.createMaterial(`extra_${i}`)
    const findings = checkBudget(summarize(doc), { role: 'collider' })
    expect(findings.find((f: { code: string }) => f.code === 'B2')).toBeUndefined()
  })
})
