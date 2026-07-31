// Merge geometry per (spatial cell, material) — draw-call reduction that does
// not cost frustum culling.
//
// WHY NOT PLAIN join()
// --------------------
// gltf-transform's join() merges every primitive that shares a material across
// the whole document. That collapses 4702 draw calls to a few dozen, and gives
// each of those a bounding sphere the size of the map — so nothing frustum-culls
// and 100 % of the city is submitted every frame regardless of where the car is
// looking. The Blender add-on has the same problem from the other direction: its
// standing rule is "one merged mesh per material family", which is city-wide by
// construction (docs/dart-racer-optimization-plan.md §1.3, §W2).
//
// Cell-local batches give both: bounded draw calls AND cost proportional to what
// the camera can see. 128 m is the default because at a ~250 m driving view
// distance and a 70° FOV it leaves ~6–12 cells visible — smaller multiplies draw
// calls, larger stops culling anything.
//
// Node names encode the cell (`cell_<ix>_<iz>_batch_<n>`) so a runtime streamer
// or LOD switch can find batches without re-deriving bounds.
//
// WHAT IS LEFT ALONE
//   - nodes carrying extras, UNLESS joinNodesWithExtras is set (see below)
//   - nodes with EXT_mesh_gpu_instancing (merging would undo the instancing)
//   - skinned meshes and morph targets
//   - primitives whose mode is not TRIANGLES
//
// NODE EXTRAS
// -----------
// The collider GLB's per-node extras are load-bearing: they carry collider
// semantics and physics materials that the game reads per node, so merging those
// nodes would destroy gameplay data. They must never be joined.
//
// The visual GLB's extras are provenance — `{objectId: "bld_7645354"}` — and
// gameplay identity lives in city_semantics.json (see src/export/bundle.ts).
// Measured on the Prague sample, 2324 of 2378 nodes carried one, which blocked
// every merge and left 4688 of 4702 draw calls standing. With
// `joinNodesWithExtras: true` those nodes merge and their extras are AGGREGATED
// onto the batch node as `mergedFrom`, so the provenance survives the merge
// instead of being silently dropped.

import { transformPrimitive, joinPrimitives } from '@gltf-transform/functions'

const DEFAULTS = { cellSizeM: 128, minPrimsToJoin: 2, joinNodesWithExtras: false }

/** Primitive AABB centre on the ground plane, after `matrix`. */
function groundCentre(prim, matrix) {
  const pos = prim.getAttribute('POSITION')
  if (!pos) return null
  const min = pos.getMin([0, 0, 0])
  const max = pos.getMax([0, 0, 0])
  // Transform the 8 AABB corners so rotation/scale are respected.
  let cx = 0
  let cz = 0
  let n = 0
  for (let i = 0; i < 8; i++) {
    const x = i & 1 ? max[0] : min[0]
    const y = i & 2 ? max[1] : min[1]
    const z = i & 4 ? max[2] : min[2]
    const w = matrix[3] * x + matrix[7] * y + matrix[11] * z + matrix[15] || 1
    cx += (matrix[0] * x + matrix[4] * y + matrix[8] * z + matrix[12]) / w
    cz += (matrix[2] * x + matrix[6] * y + matrix[10] * z + matrix[14]) / w
    n++
  }
  return [cx / n, cz / n]
}

function cellOf(centre, size) {
  if (!centre || size <= 0) return '0_0'
  const [x, z] = centre
  if (!Number.isFinite(x) || !Number.isFinite(z)) return '0_0'
  return `${Math.floor(x / size)}_${Math.floor(z / size)}`
}

/** Attribute set, so incompatible primitives are never handed to joinPrimitives. */
function attrKey(prim) {
  return prim
    .listSemantics()
    .slice()
    .sort()
    .join(',')
}

function hasExtras(node) {
  const extras = node.getExtras()
  return !!extras && Object.keys(extras).length > 0
}

function isJoinable(node, prim, joinNodesWithExtras) {
  if (hasExtras(node) && !joinNodesWithExtras) return false
  if (node.getExtension('EXT_mesh_gpu_instancing')) return false
  if (node.getSkin()) return false
  if (prim.getMode() !== 4 /* TRIANGLES */) return false
  if (prim.listTargets().length > 0) return false
  if (hasExtras(prim)) return false
  return true
}

/**
 * gltf-transform transform. Reports through `options.stats`:
 *   { cellSizeM, cells, groups, primsBefore, primsAfter, joined, skipped,
 *     extrasAggregated }
 */
export function joinByCell(options = {}) {
  const { cellSizeM, minPrimsToJoin, joinNodesWithExtras } = { ...DEFAULTS, ...options }
  const stats = options.stats || {}

  return (doc) => {
    const logger = doc.getLogger()
    const root = doc.getRoot()

    // Snapshot first: we mutate the node graph as we go.
    const work = []
    let primsBefore = 0
    let skipped = 0
    for (const node of root.listNodes()) {
      const mesh = node.getMesh()
      if (!mesh) continue
      const matrix = node.getWorldMatrix()
      for (const prim of mesh.listPrimitives()) {
        primsBefore++
        if (!isJoinable(node, prim, joinNodesWithExtras)) {
          skipped++
          continue
        }
        work.push({ node, mesh, prim, matrix })
      }
    }

    // Group by (cell, material, attribute set). A primitive referenced by more
    // than one node would be baked twice with different transforms, so it is
    // detached into a clone per node first.
    const seen = new Set()
    const groups = new Map()
    for (const item of work) {
      const key = `${cellOf(groundCentre(item.prim, item.matrix), cellSizeM)}##${
        item.prim.getMaterial()?.getName() ?? 'null'
      }##${matId(item.prim.getMaterial())}##${attrKey(item.prim)}`
      let g = groups.get(key)
      if (!g) {
        g = { cell: key.split('##')[0], material: item.prim.getMaterial(), items: [] }
        groups.set(key, g)
      }
      // Clone a primitive that is shared, so baking one node's transform into it
      // cannot corrupt the other node's copy.
      let prim = item.prim
      if (seen.has(prim)) {
        prim = prim.clone()
        item.mesh.removePrimitive(item.prim).addPrimitive(prim)
      }
      seen.add(prim)
      g.items.push({ ...item, prim })
    }

    const scene = root.listScenes()[0]
    const cells = new Set()
    let idx = 0
    let primsAfter = 0
    let joined = 0
    let extrasAggregated = 0

    for (const g of groups.values()) {
      cells.add(g.cell)
      if (g.items.length < minPrimsToJoin) {
        primsAfter += g.items.length
        continue
      }
      // Bake each node's world transform into its vertices, then merge.
      // Provenance from the source nodes is collected so the merge does not lose
      // it (see NODE EXTRAS above).
      const prims = []
      const mergedFrom = []
      for (const item of g.items) {
        if (hasExtras(item.node)) mergedFrom.push(item.node.getExtras())
        transformPrimitive(item.prim, item.matrix)
        item.mesh.removePrimitive(item.prim)
        prims.push(item.prim)
      }
      let merged
      try {
        merged = joinPrimitives(prims)
      } catch (e) {
        // Never drop geometry: put the primitives back, un-merged but correct.
        logger.warn(`joinByCell: cell ${g.cell} not joinable (${e.message}) — kept ${prims.length} primitive(s)`)
        for (let i = 0; i < prims.length; i++) {
          const holder = doc.createMesh(`cell_${g.cell}_kept_${idx}_${i}`).addPrimitive(prims[i])
          scene?.addChild(doc.createNode(`cell_${g.cell}_kept_${idx}_${i}`).setMesh(holder))
        }
        primsAfter += prims.length
        idx++
        continue
      }
      for (const p of prims) p.dispose()
      const name = `cell_${g.cell}_batch_${idx++}`
      const mesh = doc.createMesh(name).addPrimitive(merged)
      const node = doc.createNode(name).setMesh(mesh)
      if (mergedFrom.length) {
        node.setExtras({ mergedFrom })
        extrasAggregated += mergedFrom.length
      }
      scene?.addChild(node)
      primsAfter++
      joined++
    }

    // Drop the now-empty source nodes/meshes the primitives were lifted out of.
    for (const mesh of root.listMeshes()) {
      if (mesh.listPrimitives().length === 0) {
        for (const parent of mesh.listParents()) {
          if (parent.propertyType === 'Node' && parent.getMesh() === mesh) parent.dispose()
        }
        mesh.dispose()
      }
    }

    Object.assign(stats, {
      cellSizeM,
      cells: cells.size,
      groups: groups.size,
      primsBefore,
      primsAfter: primsAfter + skipped,
      joined,
      skipped,
      extrasAggregated,
    })

    logger.info(
      `joinByCell: ${primsBefore} → ${primsAfter + skipped} primitive(s) in ${cells.size} cell(s) ` +
        `of ${cellSizeM} m` +
        (skipped ? ` (${skipped} left alone: extras/instanced/non-triangle)` : '') +
        (extrasAggregated ? `; ${extrasAggregated} node extras aggregated into batch \`mergedFrom\`` : ''),
    )
  }
}

// Material identity for grouping — name can repeat, object identity cannot.
const MAT_IDS = new WeakMap()
let nextMatId = 1
function matId(m) {
  if (!m) return '0'
  let id = MAT_IDS.get(m)
  if (!id) {
    id = nextMatId++
    MAT_IDS.set(m, id)
  }
  return String(id)
}
