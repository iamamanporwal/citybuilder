import { describe, it, expect } from 'vitest'
import * as THREE from 'three'
import { optimizeSceneForExport } from '../export/optimizeScene'
import { colliderGroupMerged } from '../export/colliderGlb'
import { deriveSpawn, buildMinimapGroup } from '../export/spawn'
import type { ColliderSet } from '../physics/types'
import type { RoadSemanticsEntry } from '../export/semantics'

function boxMesh(mat: THREE.Material, x: number): THREE.Mesh {
  const m = new THREE.Mesh(new THREE.BoxGeometry(1, 1, 1), mat)
  m.position.x = x
  return m
}

describe('optimizeSceneForExport', () => {
  it('dedups identical materials and merges their geometry', () => {
    const root = new THREE.Group()
    // three visually identical meshes (distinct instances) at different positions
    for (let i = 0; i < 3; i++) {
      root.add(boxMesh(new THREE.MeshStandardMaterial({ color: '#808080', roughness: 0.5 }), i * 5))
    }
    const { group, stats } = optimizeSceneForExport(root)
    expect(stats.materialsBefore).toBe(3)
    expect(stats.materialsAfter).toBe(1)
    expect(stats.meshesBefore).toBe(3)
    expect(stats.meshesAfter).toBe(1) // one merged batch
    // merged geometry keeps all vertices (3 baked boxes)
    const merged = group.children[0] as THREE.Mesh
    expect(merged.geometry.getAttribute('position').count).toBe(72) // 24 verts * 3
  })

  it('keeps transparent materials in a separate batch', () => {
    const root = new THREE.Group()
    root.add(boxMesh(new THREE.MeshStandardMaterial({ color: '#808080' }), 0))
    root.add(boxMesh(new THREE.MeshStandardMaterial({ color: '#808080', transparent: true, opacity: 0.5 }), 5))
    const { group, stats } = optimizeSceneForExport(root)
    expect(stats.materialsAfter).toBe(2)
    expect(group.children.length).toBe(2)
  })

  it('splits multi-material meshes by group without double-emitting children', () => {
    const root = new THREE.Group()
    // multi-material parent with a single-material child mesh
    const parent = new THREE.Mesh(
      new THREE.BoxGeometry(1, 1, 1),
      [new THREE.MeshStandardMaterial({ color: '#111111' }), new THREE.MeshStandardMaterial({ color: '#222222' })],
    )
    parent.add(boxMesh(new THREE.MeshStandardMaterial({ color: '#333333' }), 2))
    root.add(parent)
    const { group, stats } = optimizeSceneForExport(root)
    expect(stats.meshesBefore).toBe(2) // parent + child
    expect(stats.multiMaterialSplit).toBe(1)
    expect(stats.multiMaterialPassthrough).toBe(0)
    // one batch per distinct material, no duplicated child
    expect(group.children.length).toBe(3)
  })

  it('bakes world transform into merged geometry (position preserved)', () => {
    const root = new THREE.Group()
    root.add(boxMesh(new THREE.MeshStandardMaterial({ color: '#123456' }), 100))
    const { group } = optimizeSceneForExport(root)
    const merged = group.children[0] as THREE.Mesh
    merged.geometry.computeBoundingBox()
    const c = new THREE.Vector3()
    merged.geometry.boundingBox!.getCenter(c)
    expect(c.x).toBeCloseTo(100, 3)
  })
})

// docs/dart-racer-optimization-plan.md §W1: metre-space UVs make the tiling
// scale a property of the object, so keeping repeat on the texture minted one
// material per object — 2382 materials for 42 images on the Prague sample.
describe('optimizeSceneForExport — UV transform baking (W1)', () => {
  function texturedMesh(repeat: [number, number], offset: [number, number], x: number, src?: THREE.Texture): THREE.Mesh {
    const tex = src ? src.clone() : new THREE.Texture()
    tex.wrapS = THREE.RepeatWrapping
    tex.wrapT = THREE.RepeatWrapping
    tex.repeat.set(repeat[0], repeat[1])
    tex.offset.set(offset[0], offset[1])
    const mat = new THREE.MeshStandardMaterial({ color: '#808080', map: tex })
    return boxMesh(mat, x)
  }

  it('collapses materials that differ only by repeat/offset into one', () => {
    const shared = new THREE.Texture()
    const root = new THREE.Group()
    // Same look, three different metre-space tilings — the measured 2382-material case
    root.add(texturedMesh([4, 4], [0, 0], 0, shared))
    root.add(texturedMesh([12.5, 3.2], [0.3, 0.7], 5, shared))
    root.add(texturedMesh([1, 1], [0, 0], 10, shared))
    const { stats } = optimizeSceneForExport(root)
    expect(stats.materialsBefore).toBe(3)
    expect(stats.materialsAfter).toBe(1)
    expect(stats.unbakeableTransforms).toBe(0)
    expect(stats.meshesAfter).toBe(1) // and therefore one draw call
  })

  it('rewrites uv as uv*repeat+offset and resets the texture to identity', () => {
    const root = new THREE.Group()
    root.add(texturedMesh([4, 8], [0.25, 0.5], 0))
    const { group } = optimizeSceneForExport(root)
    const mesh = group.children[0] as THREE.Mesh
    const uv = mesh.geometry.getAttribute('uv')
    // BoxGeometry's first uv is (0,1) → (0*4+0.25, 1*8+0.5) = (0.25, 8.5)
    expect(uv.getX(0)).toBeCloseTo(0.25, 5)
    expect(uv.getY(0)).toBeCloseTo(8.5, 5)
    const map = (mesh.material as THREE.MeshStandardMaterial).map!
    expect(map.repeat.x).toBe(1)
    expect(map.repeat.y).toBe(1)
    expect(map.offset.x).toBe(0)
    expect(map.offset.y).toBe(0)
  })

  it('leaves the source material and its texture untouched', () => {
    const root = new THREE.Group()
    const mesh = texturedMesh([4, 4], [0.5, 0], 0)
    root.add(mesh)
    optimizeSceneForExport(root)
    const map = (mesh.material as THREE.MeshStandardMaterial).map!
    expect(map.repeat.x).toBe(4) // the live editor material must survive export
    expect(map.offset.x).toBe(0.5)
    expect(mesh.geometry.getAttribute('uv').getY(0)).toBe(1) // original uv intact
  })

  it('refuses to bake a rotated transform and keeps those materials distinct', () => {
    const shared = new THREE.Texture()
    const root = new THREE.Group()
    const a = texturedMesh([4, 4], [0, 0], 0, shared)
    const b = texturedMesh([9, 9], [0, 0], 5, shared)
    ;(b.material as THREE.MeshStandardMaterial).map!.rotation = 0.4
    root.add(a, b)
    const { stats } = optimizeSceneForExport(root)
    expect(stats.unbakeableTransforms).toBe(1)
    expect(stats.materialsAfter).toBe(2) // rotated one cannot merge with the baked one
  })

  it('refuses to bake when wrapping is clamped (baked uv would leave [0,1])', () => {
    const root = new THREE.Group()
    const m = texturedMesh([4, 4], [0, 0], 0)
    const map = (m.material as THREE.MeshStandardMaterial).map!
    map.wrapS = THREE.ClampToEdgeWrapping
    root.add(m)
    const { group, stats } = optimizeSceneForExport(root)
    expect(stats.unbakeableTransforms).toBe(1)
    // uv untouched, repeat preserved — the look is still correct, just not merged
    expect((group.children[0] as THREE.Mesh).geometry.getAttribute('uv').getY(0)).toBe(1)
    expect(((group.children[0] as THREE.Mesh).material as THREE.MeshStandardMaterial).map!.repeat.x).toBe(4)
  })

  it('refuses to bake when maps disagree on repeat', () => {
    const root = new THREE.Group()
    const base = new THREE.Texture()
    base.wrapS = base.wrapT = THREE.RepeatWrapping
    base.repeat.set(4, 4)
    const nrm = new THREE.Texture()
    nrm.wrapS = nrm.wrapT = THREE.RepeatWrapping
    nrm.repeat.set(2, 2) // mismatched — baking would re-scale the normal map
    root.add(boxMesh(new THREE.MeshStandardMaterial({ map: base, normalMap: nrm }), 0))
    const { stats } = optimizeSceneForExport(root)
    expect(stats.unbakeableTransforms).toBe(1)
  })

  it('does not merge materials that genuinely differ in look', () => {
    const shared = new THREE.Texture()
    const root = new THREE.Group()
    root.add(texturedMesh([4, 4], [0, 0], 0, shared))
    const other = texturedMesh([4, 4], [0, 0], 5, shared)
    ;(other.material as THREE.MeshStandardMaterial).roughness = 0.1
    root.add(other)
    const { stats } = optimizeSceneForExport(root)
    expect(stats.materialsAfter).toBe(2)
  })
})

// Measured on the Prague sample: 2324 of 2378 meshes were two-slot buildings
// passed through untouched — 4648 of the 4702 draw calls. Splitting them is also
// fidelity cause C3 (COLOR_0 is only serialised for slot 0).
describe('optimizeSceneForExport — multi-material splitting', () => {
  function twoSlotBox(x: number, colorA = '#111111', colorB = '#222222'): THREE.Mesh {
    const m = new THREE.Mesh(new THREE.BoxGeometry(1, 1, 1), [
      new THREE.MeshStandardMaterial({ color: colorA }),
      new THREE.MeshStandardMaterial({ color: colorB }),
    ])
    m.position.x = x
    return m
  }

  it('batches many multi-material meshes down to one draw call per material', () => {
    const root = new THREE.Group()
    for (let i = 0; i < 50; i++) root.add(twoSlotBox(i * 0.5))
    const { group, stats } = optimizeSceneForExport(root, { cellSizeM: 128 })
    expect(stats.meshesBefore).toBe(50)
    expect(stats.multiMaterialSplit).toBe(50)
    // BoxGeometry has 6 groups with materialIndex 0..5, clamped to the 2 slots
    expect(stats.materialsAfter).toBe(2)
    expect(group.children.length).toBe(2) // was 50 meshes / 100 primitives
  })

  it('preserves every triangle when splitting', () => {
    const root = new THREE.Group()
    root.add(twoSlotBox(0))
    const { group } = optimizeSceneForExport(root)
    let tris = 0
    for (const c of group.children) {
      const geo = (c as THREE.Mesh).geometry
      tris += (geo.getIndex()?.count ?? geo.getAttribute('position').count) / 3
    }
    expect(tris).toBe(12) // a box is 12 triangles, none lost or duplicated
  })

  it('compacts each split piece to only the vertices it references', () => {
    const root = new THREE.Group()
    root.add(twoSlotBox(0))
    const { group } = optimizeSceneForExport(root)
    // 24 verts total in a BoxGeometry; slot 0 owns 1 of 6 faces = 4 verts
    const slot0 = group.children.find(
      (c) => ((c as THREE.Mesh).material as THREE.MeshStandardMaterial).color.getHexString() === '111111',
    ) as THREE.Mesh
    expect(slot0.geometry.getAttribute('position').count).toBe(4)
  })

  it('keeps split pieces of one object in the same cell even on a boundary', () => {
    const root = new THREE.Group()
    // straddles x=0: face bbox centres land at ±0.5, which floor()s to different
    // cells if the cell is computed per piece instead of per object
    root.add(twoSlotBox(0))
    const { stats } = optimizeSceneForExport(root, { cellSizeM: 128 })
    expect(stats.cells).toBe(1)
  })

  it('falls back to passthrough when a multi-material mesh has no groups', () => {
    const root = new THREE.Group()
    const geo = new THREE.BoxGeometry(1, 1, 1)
    geo.clearGroups()
    root.add(new THREE.Mesh(geo, [new THREE.MeshStandardMaterial(), new THREE.MeshStandardMaterial()]))
    const { group, stats } = optimizeSceneForExport(root)
    expect(stats.multiMaterialSplit).toBe(0)
    expect(stats.multiMaterialPassthrough).toBe(1)
    expect(group.children.length).toBe(1) // geometry never dropped
  })
})

// §W2: merging city-wide gives every batch a map-sized bounding sphere, so
// nothing frustum-culls. Batches must be cell-local.
describe('optimizeSceneForExport — spatial partitioning (W2)', () => {
  it('splits one material across cells so frustum culling can work', () => {
    const root = new THREE.Group()
    const mk = (x: number) => boxMesh(new THREE.MeshStandardMaterial({ color: '#808080' }), x)
    root.add(mk(0), mk(10)) // cell 0
    root.add(mk(300), mk(310)) // cell 2
    root.add(mk(-200)) // cell -2
    const { group, stats } = optimizeSceneForExport(root, { cellSizeM: 128 })
    expect(stats.materialsAfter).toBe(1)
    expect(stats.cells).toBe(3)
    expect(stats.meshesAfter).toBe(3)
    for (const child of group.children) expect(child.name).toMatch(/^cell_-?\d+_-?\d+_batch_\d+$/)
  })

  it('keeps each cell batch bounded to its cell, not to the map', () => {
    const root = new THREE.Group()
    root.add(boxMesh(new THREE.MeshStandardMaterial({ color: '#808080' }), 0))
    root.add(boxMesh(new THREE.MeshStandardMaterial({ color: '#808080' }), 1000))
    const { group } = optimizeSceneForExport(root, { cellSizeM: 128 })
    for (const child of group.children) {
      const geo = (child as THREE.Mesh).geometry
      geo.computeBoundingSphere()
      // a city-wide merge would give radius ≈ 500; cell-local stays tiny
      expect(geo.boundingSphere!.radius).toBeLessThan(10)
    }
  })

  it('cellSizeM: 0 disables partitioning (single global batch per material)', () => {
    const root = new THREE.Group()
    const mat = () => new THREE.MeshStandardMaterial({ color: '#808080' })
    root.add(boxMesh(mat(), 0), boxMesh(mat(), 1000))
    const { group, stats } = optimizeSceneForExport(root, { cellSizeM: 0 })
    expect(stats.meshesAfter).toBe(1)
    expect(group.children[0].name).toBe('batch_0')
  })

  it('partitions on the ground plane only — height does not split a cell', () => {
    const root = new THREE.Group()
    const a = boxMesh(new THREE.MeshStandardMaterial({ color: '#808080' }), 0)
    const b = boxMesh(new THREE.MeshStandardMaterial({ color: '#808080' }), 0)
    b.position.y = 400 // a tall tower must not land in a different cell
    root.add(a, b)
    const { stats } = optimizeSceneForExport(root, { cellSizeM: 128 })
    expect(stats.cells).toBe(1)
    expect(stats.meshesAfter).toBe(1)
  })
})

describe('colliderGroupMerged', () => {
  function tri(id: string, cls: 'road' | 'building', drivable: boolean, friction: number): ColliderSet['colliders'][number] {
    const g = new THREE.BoxGeometry(2, 2, 2)
    g.deleteAttribute('uv')
    g.deleteAttribute('normal')
    return {
      id,
      kind: 'trimesh',
      geometry: g,
      transform: { position: [0, 0, 0], quaternion: [0, 0, 0, 1] },
      semantics: { class: cls, featureId: id, drivable, static: true },
      material: { friction, restitution: 0 },
    }
  }

  it('merges colliders that share a physics group and keeps distinct groups apart', () => {
    const set: ColliderSet = {
      colliders: [
        tri('a', 'road', true, 0.9),
        tri('b', 'road', true, 0.9), // same group as a → merges
        tri('c', 'building', false, 0.8), // distinct group
      ],
      bounds: { minX: -10, maxX: 10, minZ: -10, maxZ: 10 },
      stats: {} as ColliderSet['stats'],
    }
    const g = colliderGroupMerged(set)
    expect(g.children.length).toBe(2) // road group + building group
    expect(g.userData.formatVersion).toBe(2)
    expect(g.userData.merged).toBe(true)
    const road = g.children.find((c) => c.userData.semantics.class === 'road')!
    expect(road.userData.semantics.merged).toBe(true)
    expect(road.userData.semantics.featureCount).toBe(2)
    expect(road.userData.semantics.drivable).toBe(true)
    expect(road.userData.physicsMaterial.friction).toBeCloseTo(0.9)
  })

  it('bakes box/cylinder primitives into merged trimeshes', () => {
    const set: ColliderSet = {
      colliders: [
        {
          id: 'wall',
          kind: 'box',
          halfExtents: [1, 1, 1],
          transform: { position: [5, 0, 0], quaternion: [0, 0, 0, 1] },
          semantics: { class: 'barrier', featureId: 'w', static: true },
          material: { friction: 0.6, restitution: 0 },
        },
      ],
      bounds: { minX: -10, maxX: 10, minZ: -10, maxZ: 10 },
      stats: {} as ColliderSet['stats'],
    }
    const g = colliderGroupMerged(set)
    expect(g.children.length).toBe(1)
    const mesh = g.children[0] as THREE.Mesh
    expect(mesh.userData.collider.kind).toBe('trimesh')
    expect(mesh.geometry.getAttribute('position')).toBeTruthy()
  })
})

describe('deriveSpawn + minimap', () => {
  function road(id: string, cls: string, opts: Partial<RoadSemanticsEntry> = {}): RoadSemanticsEntry {
    return {
      id,
      name: null,
      class: cls,
      width_m: 10,
      lanes: 2,
      oneway: false,
      bridge: false,
      tunnel: false,
      layer: 0,
      surface: null,
      marking: null,
      confidence: null,
      drivable: true,
      speed_limit_kmh: null,
      speed_limit_source: null,
      turn_lanes: null,
      roundabout: false,
      cross_section: null,
      elevation: null,
      centerline: [
        [0, 0, 0],
        [50, 0, 0],
        [100, 0, 0],
      ],
      ...opts,
    }
  }
  const bounds = { minX: -100, maxX: 200, minZ: -100, maxZ: 100 }

  it('picks a drivable, non-bridge road and faces down its centerline', () => {
    const spawn = deriveSpawn([road('r1', 'primary')], bounds)
    expect(spawn).not.toBeNull()
    expect(spawn!.road_id).toBe('r1')
    expect(spawn!.forward[0]).toBeCloseTo(1) // heading +x down the centerline
    expect(spawn!.forward[2]).toBeCloseTo(0)
  })

  it('skips bridges, tunnels and footways', () => {
    const spawn = deriveSpawn(
      [
        road('bridge', 'primary', { bridge: true }),
        road('foot', 'footway', { drivable: false }),
      ],
      bounds,
    )
    expect(spawn).toBeNull()
  })

  it('builds a minimap group with one mesh per drivable road', () => {
    const g = buildMinimapGroup([road('r1', 'primary'), road('foot', 'footway', { drivable: false })])
    expect(g.children.length).toBe(1)
  })
})
