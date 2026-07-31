import * as THREE from 'three'
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js'

// Export optimizer (fixes the game engine's "2,217 materials → draw-call storm"
// flag). The editor mints a fresh material per building (per-tint + per-instance
// UV jitter) and per road segment — thousands of one-off materials and meshes.
//
// This pass runs on a throwaway clone right before export and does three things:
//   1. Bake each material's texture transform (repeat/offset) into the geometry's
//      `uv` attribute. Every UV in this pipeline is in METRES, so the tiling
//      scale is a property of the *object*, not of the look — leaving it on the
//      texture made every object's material unique and defeated step 2 entirely.
//      Measured on the Prague sample before this: 2382 materials / 4702
//      primitives for 42 unique images, ≈47 ms/frame of draw submission.
//      See docs/dart-racer-optimization-plan.md §W1.
//   2. Deduplicate materials by visual signature. With the transform baked out,
//      the only remaining per-instance difference is gone and identical looks
//      collapse to a handful of shared materials.
//   3. Merge geometry per (spatial cell, material) into batched meshes. Merging
//      *city-wide* would cut draw calls but give every batch a bounding sphere
//      the size of the map, so nothing frustum-culls and 100 % of the city is
//      submitted every frame. Cell-local batches keep cost proportional to what
//      the camera can see. See §W2.
//
// The visual GLB is only render + raycast source — gameplay identity lives in
// city_semantics.json — so flattening per-object nodes is safe.

const KEEP_ATTRS = new Set(['position', 'normal', 'uv', 'color'])

/**
 * Cell edge in metres for step 3.
 *
 * Measured, not guessed — `npm run bake -- <scene>.glb --sweep` on the Prague
 * sample, worst-case draw calls / triangles inside a 250 m view:
 *
 *     cell    cells   file draws   visible draws   visible tris
 *      64      644         3153             503         26 k
 *     128      218         2123             370         71 k
 *     256       74         1123             221         81 k   ← chosen
 *     512       23          479             135        731 k
 *
 * 256 m is the smallest cell that fits the 400-draw-call budget (§2). 512 m
 * halves draw calls again but submits 9× the triangles the camera cannot see,
 * because coarse cells stop culling: on this geometry triangles are cheap and
 * draw calls are not, but not 9× cheap. Re-run the sweep for a different map
 * size or view distance.
 */
export const DEFAULT_CELL_SIZE_M = 256

const TEX_SLOTS = ['map', 'normalMap', 'roughnessMap', 'metalnessMap', 'emissiveMap', 'aoMap'] as const

function q(v: number): number {
  return Math.round(v * 1000) / 1000
}

/** Scale+offset applied to `uv` before sampling: uv' = uv * s + o. */
interface UvTransform {
  su: number
  sv: number
  ou: number
  ov: number
}

const IDENTITY_UV: UvTransform = { su: 1, sv: 1, ou: 0, ov: 0 }

function isIdentity(t: UvTransform): boolean {
  return t.su === 1 && t.sv === 1 && t.ou === 0 && t.ov === 0
}

function textures(m: THREE.Material): THREE.Texture[] {
  const s = m as unknown as Record<string, THREE.Texture | undefined>
  return TEX_SLOTS.map((slot) => s[slot]).filter((t): t is THREE.Texture => !!t)
}

/**
 * The transform we can safely bake into UVs, or null when we must leave the
 * material's textures alone. Baking is only sound when
 *   - every map on the material agrees on repeat AND offset (three.js supports
 *     one transform per material anyway, but a mismatch here would silently
 *     re-scale the normal map against the base colour), and
 *   - there is no rotation (a rotated transform is not expressible as a
 *     per-vertex scale+offset without also rotating about `center`), and
 *   - wrapping is REPEAT on both axes, since baked UVs leave [0,1].
 */
export type UvRefusal = 'rotation' | 'wrap' | 'slot-mismatch'

function bakeableUvTransform(m: THREE.Material, reasons?: Record<string, number>): UvTransform | null {
  const note = (r: UvRefusal) => {
    if (reasons) reasons[r] = (reasons[r] || 0) + 1
    return null
  }
  const maps = textures(m)
  if (maps.length === 0) return IDENTITY_UV // nothing to bake, nothing to block
  const first = maps[0]

  // Agreement across slots is required whatever the transform is: two maps at
  // different scales cannot be folded into one UV set.
  for (const t of maps) {
    if (q(t.repeat.x) !== q(first.repeat.x) || q(t.repeat.y) !== q(first.repeat.y)) return note('slot-mismatch')
    if (q(t.offset.x) !== q(first.offset.x) || q(t.offset.y) !== q(first.offset.y)) return note('slot-mismatch')
  }

  const xf = { su: first.repeat.x, sv: first.repeat.y, ou: first.offset.x, ov: first.offset.y }
  // An identity transform is a no-op to bake, so the wrap and rotation
  // constraints do not apply — those only exist because baking pushes UVs
  // outside [0,1]. Checking them first wrongly refused 433 CLAMP_TO_EDGE decal
  // materials that had nothing to bake in the first place, and kept them
  // unmergeable for no gain.
  if (isIdentity(xf)) return IDENTITY_UV
  for (const t of maps) {
    if (t.rotation !== 0) return note('rotation')
    if (t.wrapS !== THREE.RepeatWrapping || t.wrapT !== THREE.RepeatWrapping) return note('wrap')
  }
  return xf
}

function texId(t: THREE.Texture | null | undefined, baked: boolean): string {
  if (!t) return '-'
  // source.uuid is shared across Texture.clone() (clones copy the source ref),
  // so per-instance cloned maps of the same canvas collapse here. When the
  // transform has been baked into the geometry's UVs, repeat/offset are no
  // longer part of the look and MUST NOT split the signature — that omission is
  // the whole point of step 1.
  const xf = baked ? '' : `:${q(t.repeat.x)}x${q(t.repeat.y)}:${q(t.offset.x)},${q(t.offset.y)}`
  return `${t.source?.uuid ?? t.uuid}${xf}:${t.colorSpace}`
}

/** Visual signature of a material, ignoring any UV transform we baked out. */
function materialSignature(m: THREE.Material, baked: boolean): string {
  const s = m as unknown as {
    color?: THREE.Color
    emissive?: THREE.Color
    emissiveIntensity?: number
    roughness?: number
    metalness?: number
    map?: THREE.Texture
    normalMap?: THREE.Texture
    roughnessMap?: THREE.Texture
    metalnessMap?: THREE.Texture
    emissiveMap?: THREE.Texture
    vertexColors?: boolean
    alphaTest?: number
  }
  return [
    m.type,
    s.color ? s.color.getHexString() : '-',
    s.emissive ? s.emissive.getHexString() : '-',
    s.emissiveIntensity ?? '-',
    s.roughness ?? '-',
    s.metalness ?? '-',
    m.transparent ? '1' : '0',
    q(m.opacity),
    m.side,
    m.depthWrite ? '1' : '0',
    q(m.alphaTest ?? 0),
    s.vertexColors ? '1' : '0',
    texId(s.map, baked),
    texId(s.normalMap, baked),
    texId(s.roughnessMap, baked),
    texId(s.metalnessMap, baked),
    texId(s.emissiveMap, baked),
  ].join('|')
}

/**
 * Canonical instance for a signature. A CLONE, so the live editor materials are
 * untouched on export. When the UV transform was baked into geometry the clone's
 * textures are reset to the identity transform; otherwise only the per-instance
 * offset jitter is dropped (geometry merging already destroys it).
 * Cloned textures share their .source, so GLTFExporter still dedups the image.
 */
function canonicalize(m: THREE.Material, baked: boolean): THREE.Material {
  const clone = m.clone()
  const s = clone as unknown as Record<string, THREE.Texture | undefined>
  for (const slot of TEX_SLOTS) {
    const tex = s[slot]
    if (!tex) continue
    if (baked) {
      if (tex.repeat.x !== 1 || tex.repeat.y !== 1 || tex.offset.x !== 0 || tex.offset.y !== 0) {
        const t = tex.clone()
        t.repeat.set(1, 1)
        t.offset.set(0, 0)
        s[slot] = t
      }
    } else if (tex.offset.x !== 0 || tex.offset.y !== 0) {
      const t = tex.clone()
      t.offset.set(0, 0)
      s[slot] = t
    }
  }
  return clone
}

/** Rewrite `uv` in place as uv * scale + offset. No-op for the identity. */
function applyUvTransform(g: THREE.BufferGeometry, t: UvTransform): void {
  if (isIdentity(t)) return
  const uv = g.getAttribute('uv')
  if (!uv) return
  // A shared/interleaved source would leak the rewrite into other geometry.
  const src = uv.array as ArrayLike<number>
  const out = new Float32Array(uv.count * 2)
  for (let i = 0; i < uv.count; i++) {
    out[i * 2] = src[i * uv.itemSize] * t.su + t.ou
    out[i * 2 + 1] = src[i * uv.itemSize + 1] * t.sv + t.ov
  }
  g.setAttribute('uv', new THREE.BufferAttribute(out, 2))
}

/** World-bake a geometry and normalize it for merging (indexed, common attrs). */
function prepGeometry(geo: THREE.BufferGeometry, matrix: THREE.Matrix4, uv: UvTransform): THREE.BufferGeometry | null {
  if (!geo.getAttribute('position')) return null
  const g = geo.clone()
  g.morphAttributes = {}
  for (const name of Object.keys(g.attributes)) {
    if (!KEEP_ATTRS.has(name)) g.deleteAttribute(name)
  }
  g.applyMatrix4(matrix)
  applyUvTransform(g, uv)
  if (!g.getIndex()) {
    const count = g.getAttribute('position').count
    const arr = count > 65535 ? new Uint32Array(count) : new Uint16Array(count)
    for (let i = 0; i < count; i++) arr[i] = i
    g.setIndex(new THREE.BufferAttribute(arr, 1))
  }
  return g
}

function attributeSignature(g: THREE.BufferGeometry): string {
  return Object.keys(g.attributes).sort().join(',')
}

/**
 * Split a multi-material geometry into one single-material geometry per group,
 * compacting each piece to only the vertices it references.
 *
 * Measured on the Prague sample: 2324 of 2378 meshes were two-slot buildings
 * (wall + roof) that the old passthrough branch left untouched — 4648 of the
 * 4702 draw calls, and every one of them unmergeable. Splitting them here is
 * also the fix for docs/dart-racer-render-fidelity-plan.md C3: Blender's glTF
 * writer only serialises COLOR_0 for slot 0 of a multi-material mesh, so facade
 * palette tint on slots 1+ never reached the engine. After the split every
 * piece IS slot 0 of its own mesh.
 *
 * Returns null when the geometry carries no usable groups (nothing to split on).
 */
function splitByGroups(geo: THREE.BufferGeometry, count: number): { geo: THREE.BufferGeometry; materialIndex: number }[] | null {
  const groups = geo.groups
  if (!groups || groups.length === 0) return null
  const index = geo.getIndex()
  const out: { geo: THREE.BufferGeometry; materialIndex: number }[] = []

  for (const group of groups) {
    const start = group.start
    // A group count of Infinity means "to the end" in three.js.
    const total = index ? index.count : geo.getAttribute('position').count
    const len = Math.min(group.count === Infinity ? total - start : group.count, total - start)
    if (len <= 0) continue

    // Vertices this group actually touches, in first-use order (stable output).
    const remap = new Map<number, number>()
    const localIndex = new Uint32Array(len)
    for (let i = 0; i < len; i++) {
      const vi = index ? index.getX(start + i) : start + i
      let local = remap.get(vi)
      if (local === undefined) {
        local = remap.size
        remap.set(vi, local)
      }
      localIndex[i] = local
    }

    const sub = new THREE.BufferGeometry()
    for (const [name, attr] of Object.entries(geo.attributes)) {
      const src = attr as THREE.BufferAttribute
      const items = src.itemSize
      const dst = new Float32Array(remap.size * items)
      for (const [vi, local] of remap) {
        for (let c = 0; c < items; c++) dst[local * items + c] = src.array[vi * items + c] as number
      }
      sub.setAttribute(name, new THREE.BufferAttribute(dst, items, src.normalized))
    }
    const idxArr = remap.size > 65535 ? localIndex : new Uint16Array(localIndex)
    sub.setIndex(new THREE.BufferAttribute(idxArr, 1))
    out.push({ geo: sub, materialIndex: Math.min(group.materialIndex ?? 0, count - 1) })
  }
  return out.length > 0 ? out : null
}

/**
 * Grid cell of a mesh's world-space bounding-box centre, on the ground plane.
 *
 * Assigned per SOURCE OBJECT, never per split piece: a unit cube's six faces
 * have bbox centres at ±0.5, which `Math.floor(x / size)` puts in different
 * cells whenever the object sits on a boundary. That would fragment one small
 * building into three batches and defeat the batching it exists to enable.
 * Object-coherent cells are also what a runtime streamer wants — an object
 * arrives as a unit or not at all.
 */
const _centre = new THREE.Vector3()
function cellKeyForMesh(g: THREE.BufferGeometry, matrix: THREE.Matrix4, size: number): string {
  if (size <= 0) return '0_0'
  g.computeBoundingBox()
  const bb = g.boundingBox
  if (!bb) return '0_0'
  bb.getCenter(_centre).applyMatrix4(matrix)
  if (!Number.isFinite(_centre.x) || !Number.isFinite(_centre.z)) return '0_0'
  return `${Math.floor(_centre.x / size)}_${Math.floor(_centre.z / size)}`
}

export interface OptimizeStats {
  materialsBefore: number
  materialsAfter: number
  meshesBefore: number
  meshesAfter: number
  /** Distinct spatial cells that received geometry (1 when cells are disabled). */
  cells: number
  /** Materials whose texture transform could not be baked into UVs (rotation,
   *  clamped wrapping, or maps disagreeing on repeat). Each one is a material
   *  that stays per-object; a non-zero count here is a lead, not a failure. */
  unbakeableTransforms: number
  /** Why each refusal happened — the lead for fixing the remaining materials. */
  unbakeableReasons: Record<string, number>
  /** Multi-material meshes split into per-material pieces so they could batch. */
  multiMaterialSplit: number
  /** Multi-material meshes with no usable groups — emitted unmerged. */
  multiMaterialPassthrough: number
}

export interface OptimizeOptions {
  /** Cell edge in metres. 0 disables spatial partitioning (single global batch
   *  per material) — only sensible for small props or the minimap. */
  cellSizeM?: number
}

/**
 * Returns a new Group with deduped materials and geometry merged per
 * (cell, material), plus stats.
 * Never drops geometry: if a bucket can't be merged it is emitted unmerged.
 */
export function optimizeSceneForExport(
  root: THREE.Object3D,
  opts: OptimizeOptions = {},
): { group: THREE.Group; stats: OptimizeStats } {
  const cellSizeM = opts.cellSizeM ?? DEFAULT_CELL_SIZE_M
  root.updateMatrixWorld(true)

  const canonical = new Map<string, THREE.Material>()
  const seenMaterials = new Set<THREE.Material>()
  const buckets = new Map<string, { mat: THREE.Material; geos: THREE.BufferGeometry[]; cell: string }>()
  const cells = new Set<string>()
  const passthrough: THREE.Object3D[] = []
  let meshesBefore = 0
  let unbakeableTransforms = 0
  const unbakeableReasons: Record<string, number> = {}
  let multiMaterialSplit = 0
  let multiMaterialPassthrough = 0

  /** Bucket one single-material piece by (cell, material signature, attributes). */
  const addPiece = (geo: THREE.BufferGeometry, mat: THREE.Material, matrix: THREE.Matrix4, cell: string) => {
    seenMaterials.add(mat)
    const plan = bakeableUvTransform(mat, unbakeableReasons)
    const baked = plan !== null
    if (!baked) unbakeableTransforms++
    const sig = materialSignature(mat, baked)
    let canon = canonical.get(sig)
    if (!canon) {
      canon = canonicalize(mat, baked)
      canonical.set(sig, canon)
    }

    const g = prepGeometry(geo, matrix, plan ?? IDENTITY_UV)
    if (!g) return
    cells.add(cell)
    const key = `${cell}##${sig}##${attributeSignature(g)}`
    let bucket = buckets.get(key)
    if (!bucket) {
      bucket = { mat: canon, geos: [], cell }
      buckets.set(key, bucket)
    }
    bucket.geos.push(g)
  }

  root.traverse((o) => {
    const mesh = o as THREE.Mesh
    if (!mesh.isMesh) return
    const geo = mesh.geometry
    if (!geo || !geo.getAttribute('position')) return
    meshesBefore++
    const cell = cellKeyForMesh(geo, mesh.matrixWorld, cellSizeM)

    // Multi-material meshes reference geometry groups. Splitting them into one
    // single-material piece per group is what lets them batch at all — see
    // splitByGroups(). Only a mesh with no usable groups falls back to
    // passthrough, and each one of those is a permanent draw call.
    if (Array.isArray(mesh.material)) {
      const mats = mesh.material
      const pieces = splitByGroups(geo, mats.length)
      if (pieces) {
        multiMaterialSplit++
        for (const piece of pieces) {
          const mat = mats[piece.materialIndex]
          if (!mat) continue
          addPiece(piece.geo, mat, mesh.matrixWorld, cell)
        }
        return
      }
      multiMaterialPassthrough++
      // clone(false): children are visited separately by traverse() — a recursive
      // clone would double-emit them
      const clone = mesh.clone(false)
      clone.geometry = geo.clone().applyMatrix4(mesh.matrixWorld)
      clone.position.set(0, 0, 0)
      clone.quaternion.identity()
      clone.scale.set(1, 1, 1)
      mats.forEach((m) => seenMaterials.add(m))
      passthrough.push(clone)
      return
    }

    addPiece(geo, mesh.material as THREE.Material, mesh.matrixWorld, cell)
  })

  const group = new THREE.Group()
  group.name = root.name || 'citybuilder_scene'
  let idx = 0
  for (const b of buckets.values()) {
    let merged: THREE.BufferGeometry | null = null
    try {
      merged = b.geos.length === 1 ? b.geos[0] : mergeGeometries(b.geos, false)
    } catch {
      merged = null
    }
    if (merged) {
      const mesh = new THREE.Mesh(merged, b.mat)
      // Name carries the cell so a runtime streamer / LOD switch can find it
      // without re-deriving bounds. Kept stable across exports (bucket insertion
      // order is deterministic for a deterministic scene).
      mesh.name = cellSizeM > 0 ? `cell_${b.cell}_batch_${idx++}` : `batch_${idx++}`
      group.add(mesh)
    } else {
      // merge failed (shouldn't happen after normalization) — never drop geometry
      b.geos.forEach((g) => group.add(new THREE.Mesh(g, b.mat)))
    }
  }
  for (const p of passthrough) group.add(p)

  return {
    group,
    stats: {
      materialsBefore: seenMaterials.size,
      materialsAfter: canonical.size,
      meshesBefore,
      meshesAfter: group.children.length,
      cells: cells.size || 1,
      unbakeableTransforms,
      unbakeableReasons,
      multiMaterialSplit,
      multiMaterialPassthrough,
    },
  }
}
