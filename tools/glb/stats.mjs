// Budget accounting for a GLB, in the same vocabulary as
// citybuilder_osm/glbaudit.py so the JS bake step and the Python export gate
// cannot disagree about what "draw calls" or "texture VRAM" mean.
//
// Thresholds are the contract in docs/dart-racer-optimization-plan.md §2.

/** Desktop 1080p / 60 FPS budgets. Mobile column lives in the plan doc. */
export const BUDGETS = {
  drawCalls: 400,
  materials: 40,
  triangles: 1_500_000,
  textureVramMB: 192,
  fileMB: 12,
}

const BYTES_PER_PX = {
  // Uncompressed formats decompress to full RGBA on the GPU regardless of how
  // small the PNG/JPEG on disk was. This is the number that kills a browser tab:
  // the Blender bake path lands at ~1.1 GB while shipping a ~60 MB file.
  'image/png': 4,
  'image/jpeg': 4,
  'image/webp': 4,
  // KTX2/Basis stays compressed in VRAM. ETC1S ≈ 0.5 B/px, UASTC ≈ 1 B/px; we
  // cannot tell which from the container alone, so assume the pessimistic one.
  'image/ktx2': 1,
}

const MIP_FACTOR = 4 / 3 // full mip chain

/**
 * Texture VRAM estimate in bytes. Needs pixel dimensions, which a GLB does not
 * state directly — pass `dimensions` as a Map<imageIndex, [w,h]> when known
 * (gltf-transform can read them), else the byte length is used as a floor and
 * the result is flagged approximate.
 */
export function textureVramBytes(images, dimensions = null) {
  let total = 0
  let approx = false
  images.forEach((img, i) => {
    const perPx = BYTES_PER_PX[img.mimeType] ?? 4
    const dim = dimensions?.get(i)
    if (dim) {
      total += dim[0] * dim[1] * perPx * MIP_FACTOR
    } else {
      // Unknown dimensions: a compressed file is a poor proxy for pixel count,
      // so assume a conservative 8:1 on-disk ratio for PNG/JPEG.
      approx = true
      total += (img.bytes || 0) * (img.mimeType === 'image/ktx2' ? 1 : 8) * MIP_FACTOR
    }
  })
  return { bytes: total, approx }
}

/** Draw calls = primitives actually referenced by scene nodes, counting reuse. */
export function drawCallCount(doc) {
  const root = doc.getRoot()
  let calls = 0
  for (const node of root.listNodes()) {
    const mesh = node.getMesh()
    if (!mesh) continue
    // A gpu-instanced node draws once for the whole batch, which is the point.
    calls += mesh.listPrimitives().length
  }
  return calls
}

/** Ground-plane centre of a node's mesh, in world space. */
function nodeGroundCentre(node) {
  const mesh = node.getMesh()
  if (!mesh) return null
  let sx = 0
  let sz = 0
  let n = 0
  const m = node.getWorldMatrix()
  for (const prim of mesh.listPrimitives()) {
    const pos = prim.getAttribute('POSITION')
    if (!pos) continue
    const min = pos.getMin([0, 0, 0])
    const max = pos.getMax([0, 0, 0])
    const x = (min[0] + max[0]) / 2
    const y = (min[1] + max[1]) / 2
    const z = (min[2] + max[2]) / 2
    sx += m[0] * x + m[4] * y + m[8] * z + m[12]
    sz += m[2] * x + m[6] * y + m[10] * z + m[14]
    n++
  }
  return n > 0 ? [sx / n, sz / n] : null
}

/**
 * Worst-case draw calls a camera can submit in one frame.
 *
 * The file total stops being the interesting number once geometry is partitioned
 * spatially: a 2.9 km map at 128 m cells holds 218 cells, but a driving camera
 * with a ~250 m view distance only ever sees a handful of them. What determines
 * frame time is the DENSEST window of cells the camera can be looking at, which
 * is what this returns — the max over all camera positions of the draw calls
 * inside a (2·viewRadius)² footprint.
 *
 * This is a deliberate over-estimate: it uses an axis-aligned square rather than
 * a frustum, so it counts geometry behind the camera too. A real frustum sees
 * roughly a third of it.
 */
export function visibleDrawCalls(doc, { viewRadiusM = 250, cellSizeM = 128 } = {}) {
  const root = doc.getRoot()
  const grid = new Map() // "ix_iz" -> {calls, tris}
  let unplaced = 0
  let unplacedTris = 0
  for (const node of root.listNodes()) {
    const mesh = node.getMesh()
    if (!mesh) continue
    const calls = mesh.listPrimitives().length
    let tris = 0
    for (const prim of mesh.listPrimitives()) {
      const idx = prim.getIndices()
      const pos = prim.getAttribute('POSITION')
      tris += Math.floor((idx ? idx.getCount() : pos ? pos.getCount() : 0) / 3)
    }
    const c = nodeGroundCentre(node)
    if (!c || !Number.isFinite(c[0]) || !Number.isFinite(c[1])) {
      unplaced += calls
      unplacedTris += tris
      continue
    }
    const key = `${Math.floor(c[0] / cellSizeM)}_${Math.floor(c[1] / cellSizeM)}`
    const bin = grid.get(key) || { calls: 0, tris: 0 }
    bin.calls += calls
    bin.tris += tris
    grid.set(key, bin)
  }
  if (grid.size === 0) {
    return { visible: unplaced, visibleTris: unplacedTris, cells: 0, window: 0, unplaced }
  }

  // +1 because the camera is not aligned to the grid: a 500 m window straddling
  // cell boundaries touches one more cell per axis than 500/cellSize suggests.
  // Without it a 512 m cell reports a 1×1 window, which is impossible.
  const span = Math.ceil((2 * viewRadiusM) / cellSizeM) + 1
  const keys = [...grid.keys()].map((k) => k.split('_').map(Number))
  const minIx = Math.min(...keys.map((k) => k[0]))
  const maxIx = Math.max(...keys.map((k) => k[0]))
  const minIz = Math.min(...keys.map((k) => k[1]))
  const maxIz = Math.max(...keys.map((k) => k[1]))

  let worst = 0
  let worstTris = 0
  for (let ix = minIx - span; ix <= maxIx; ix++) {
    for (let iz = minIz - span; iz <= maxIz; iz++) {
      let calls = 0
      let tris = 0
      for (let dx = 0; dx < span; dx++) {
        for (let dz = 0; dz < span; dz++) {
          const bin = grid.get(`${ix + dx}_${iz + dz}`)
          if (bin) {
            calls += bin.calls
            tris += bin.tris
          }
        }
      }
      // Ranked by draw calls — the CPU-side cost this budget exists to bound.
      if (calls > worst) {
        worst = calls
        worstTris = tris
      }
    }
  }
  // Geometry with no derivable position (or a single map-wide mesh) is always
  // submitted, so it is added to every window.
  return {
    visible: worst + unplaced,
    visibleTris: worstTris + unplacedTris,
    cells: grid.size,
    window: span,
    unplaced,
  }
}

export function summarize(doc, fileBytes = null, { viewRadiusM = 250, cellSizeM = 128 } = {}) {
  const root = doc.getRoot()
  let triangles = 0
  let vertices = 0
  let primitives = 0
  for (const mesh of root.listMeshes()) {
    for (const prim of mesh.listPrimitives()) {
      primitives++
      const pos = prim.getAttribute('POSITION')
      const idx = prim.getIndices()
      vertices += pos ? pos.getCount() : 0
      triangles += Math.floor((idx ? idx.getCount() : pos ? pos.getCount() : 0) / 3)
    }
  }

  // getSize() parses the image header and throws on a truncated or malformed
  // one. A bad texture must not take down the whole report — an unknown size
  // just falls back to the byte-length heuristic and flags the estimate.
  const images = root.listTextures().map((t) => {
    let size = null
    try {
      size = t.getSize()
    } catch {
      size = null
    }
    return { mimeType: t.getMimeType(), bytes: t.getImage()?.byteLength ?? 0, size }
  })
  const dims = new Map()
  images.forEach((img, i) => {
    if (img.size) dims.set(i, img.size)
  })
  const vram = textureVramBytes(images, dims)

  const exts = root.listExtensionsUsed().map((e) => e.extensionName)
  const vis = visibleDrawCalls(doc, { viewRadiusM, cellSizeM })

  return {
    fileMB: fileBytes == null ? null : fileBytes / 1e6,
    nodes: root.listNodes().length,
    meshes: root.listMeshes().length,
    primitives,
    drawCalls: drawCallCount(doc),
    visibleDrawCalls: vis.visible,
    visibleTriangles: vis.visibleTris,
    occupiedCells: vis.cells,
    viewWindowCells: vis.window,
    unplacedDrawCalls: vis.unplaced,
    viewRadiusM,
    cellSizeM,
    materials: root.listMaterials().length,
    textures: root.listTextures().length,
    triangles,
    vertices,
    vertsPerTri: triangles > 0 ? vertices / triangles : 0,
    textureVramMB: vram.bytes / 1e6,
    textureVramApprox: vram.approx,
    extensions: exts,
    compressed: exts.some((e) => e === 'KHR_draco_mesh_compression' || e === 'EXT_meshopt_compression'),
    basisu: exts.includes('KHR_texture_basisu'),
    instanced: exts.includes('EXT_mesh_gpu_instancing'),
  }
}

/** [{level, code, message}] against §2. `role` relaxes rules for non-visual GLBs. */
export function checkBudget(s, { role = 'scene', budgets = BUDGETS } = {}) {
  const out = []
  const fail = (code, message) => out.push({ level: 'FAIL', code, message })
  const warn = (code, message) => out.push({ level: 'WARN', code, message })

  // The budget is on what a camera SUBMITS, not on what the file contains: once
  // geometry is cell-partitioned the file total is dominated by cells the camera
  // will never see at the same time. §2.
  if (s.visibleDrawCalls > budgets.drawCalls) {
    fail(
      'B1',
      `~${s.visibleDrawCalls} draw calls visible in the worst-case ${s.viewRadiusM} m view ` +
        `(${s.drawCalls} in the file, ${s.occupiedCells} cell(s) of ${s.cellSizeM} m) > budget ` +
        `${budgets.drawCalls} (§2). Median-20-triangle primitives are the usual cause — see §W1/§W2.`,
    )
  }
  if (s.unplacedDrawCalls > budgets.drawCalls / 4) {
    warn(
      'B9',
      `${s.unplacedDrawCalls} draw call(s) have no derivable position (map-wide meshes) — always submitted, never culled (§W2).`,
    )
  }
  if (role === 'scene' && s.materials > budgets.materials) {
    warn('B2', `${s.materials} materials > budget ${budgets.materials}. If images ≪ materials, the texture transform is still on the textures (§W1).`)
  }
  if (s.visibleTriangles > budgets.triangles) {
    warn(
      'B3',
      `~${s.visibleTriangles.toLocaleString()} triangles visible in the worst-case ${s.viewRadiusM} m view ` +
        `(${s.triangles.toLocaleString()} in the file) > budget ${budgets.triangles.toLocaleString()} — needs LOD (§W4).`,
    )
  }
  if (role === 'scene' && s.textures > 0 && s.textureVramMB > budgets.textureVramMB) {
    fail('B4', `~${s.textureVramMB.toFixed(0)} MB texture VRAM > budget ${budgets.textureVramMB} MB${s.textureVramApprox ? ' (estimated)' : ''}. PNG/JPEG decompress to full RGBA on the GPU; KTX2 stays compressed (§W3).`)
  }
  if (s.fileMB != null && s.fileMB > budgets.fileMB) {
    warn('B5', `${s.fileMB.toFixed(1)} MB download > budget ${budgets.fileMB} MB.`)
  }
  if (!s.compressed && (s.fileMB == null || s.fileMB > 4)) {
    warn('B6', 'no mesh compression (Draco / meshopt) — typically 4–6× on this geometry (§W6).')
  }
  if (role === 'scene' && s.textures > 0 && !s.basisu) {
    warn('B7', `${s.textures} texture(s) are PNG/JPEG, not KTX2 — full-size VRAM on load (§W3).`)
  }
  // Architectural geometry legitimately duplicates vertices: every building
  // corner is a hard edge, so its vertices differ in NORMAL and cannot weld.
  // Measured on the Prague sample: 2.07 unwelded → 1.24 welded, and 1.24 is the
  // floor for this content. A smooth closed surface would reach ~0.5–0.6; the
  // threshold sits above the hard-edge floor so it flags unwelded, not hard-edged.
  if (s.vertsPerTri > 1.5 && s.triangles > 1000) {
    warn('B8', `${s.vertsPerTri.toFixed(2)} vertices per triangle — geometry looks unwelded (hard-edged architecture welds to ~1.2; 2.0+ means no welding at all). Run weld() (§W1.4).`)
  }
  return out
}

export function fmtMB(bytes) {
  return `${(bytes / 1_048_576).toFixed(2)} MB`
}

/** One-line-per-metric report, stable enough to diff between runs. */
export function formatSummary(label, s) {
  const L = []
  L.push(`${label}`)
  L.push(
    `  draw calls ${s.drawCalls} file / ~${s.visibleDrawCalls} visible @ ${s.viewRadiusM} m ` +
      `(${s.occupiedCells} cell(s) of ${s.cellSizeM} m)   materials ${s.materials}   textures ${s.textures}`,
  )
  L.push(
    `  tris ${s.triangles.toLocaleString()} file / ~${s.visibleTriangles.toLocaleString()} visible   ` +
      `verts ${s.vertices.toLocaleString()} (${s.vertsPerTri.toFixed(2)}/tri)`,
  )
  L.push(
    `  texture VRAM ~${s.textureVramMB.toFixed(1)} MB${s.textureVramApprox ? ' (est)' : ''}   ` +
      `${s.fileMB != null ? `file ${s.fileMB.toFixed(2)} MB   ` : ''}` +
      `mesh-compressed ${s.compressed ? 'yes' : 'NO'}   ktx2 ${s.basisu ? 'yes' : 'NO'}   instanced ${s.instanced ? 'yes' : 'no'}`,
  )
  return L.join('\n')
}
