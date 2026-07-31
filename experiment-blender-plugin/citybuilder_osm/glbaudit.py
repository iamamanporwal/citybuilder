"""Inspect / audit a glTF-binary export — pure stdlib, no bpy, no deps.

Used two ways: as the export gate inside CITYBUILDER_OT_export_game (a bad
export is reported in Blender, not discovered in-engine a day later), and as a
CLI via tools/inspect_glb.py.

    python3 citybuilder_osm/glbaudit.py city_scene.glb [--json] [--strict]

Why this exists: Blender's glTF exporter silently drops any material input it
cannot translate — a procedural node chain on Base Color exports as *no*
texture and a white ``baseColorFactor``. In-engine that reads as "the model
loaded fine but everything is white", with nothing in the export log to
explain it. This tool turns that failure into a named, testable assertion.

Audit rules (FAIL = the export will look wrong in-engine):
  F1  material has no baseColorTexture and a near-white baseColorFactor
  F2  no images embedded at all
  F3  a material samples a texture but a primitive using it has no TEXCOORD_0
  F4  a mesh primitive has no NORMAL (engine flat-shades or renders black)
  F5  alphaMode MASK material is not doubleSided — crossed foliage cards
      disappear from one side (fidelity plan C9)
  F6  a material's texture slots disagree on KHR_texture_transform — engines
      support ONE transform per material, so normal/ORM tile against the base
      colour (fidelity plan C2)
WARN = works, but not production grade:
  W1  material has a texture but no normal map
  W2  no mesh compression (KHR_draco_mesh_compression / EXT_meshopt) on a big file
  W3  no KHR_texture_basisu — PNG/JPEG textures decompress to full-size VRAM
  W4  high unique-material count (draw-call pressure)
  W5  alphaMode BLEND — no depth write, so it sorts badly and draws through
      buildings; MASK is one draw and correct (fidelity plan C11)
  W6  KHR_texture_transform in use — a loader that ignores it, or supports only
      one transform per material, renders these surfaces as one stretched texel
      (fidelity plan C1). Flatten it into UVs: tools/glb/flattenTextureTransform.mjs

Budget rules (docs/dart-racer-optimization-plan.md §2 — the export contract):
  B1  draw calls over budget
  B2  unique materials over budget
  B4  estimated texture VRAM over budget. THIS IS THE ONE THAT KILLS THE BLENDER
      PATH: PNG/JPEG decompress to full RGBA on the GPU, so ~70 materials x ~3
      maps at 1024-2048 px reside as ~1.1 GB while the file is only ~60 MB.
  B8  geometry looks unwelded

    python3 citybuilder_osm/glbaudit.py city_scene.glb [--json] [--strict] [--no-budget]
"""
import base64
import json
import os
import struct
import sys

GLB_MAGIC = 0x46546C67          # 'glTF'
CHUNK_JSON = 0x4E4F534A         # 'JSON'
CHUNK_BIN = 0x004E4942          # 'BIN\0'

WHITE_EPS = 0.02                # baseColorFactor this close to 1.0 counts as white
BIG_FILE_MB = 8.0               # above this, compression stops being optional
MANY_MATERIALS = 60             # above this, draw calls need attention

# Desktop 1080p / 60 FPS contract (§2). The mobile column lives in the plan doc.
BUDGETS = {
    "draw_calls": 400,
    "materials": 40,
    "triangles": 1_500_000,
    "texture_vram_mb": 192,
    "file_mb": 12.0,
    "verts_per_tri": 1.5,
}

# GPU bytes per pixel once resident. PNG/JPEG are decompressed to RGBA; KTX2
# stays compressed (ETC1S ~0.5, UASTC ~1.0 — assume the pessimistic one).
GPU_BYTES_PER_PX = {
    "image/png": 4.0,
    "image/jpeg": 4.0,
    "image/webp": 4.0,
    "image/ktx2": 1.0,
}
MIP_FACTOR = 4.0 / 3.0          # a full mip chain is 1/3 more than the base level


# ---- container -------------------------------------------------------------------

def read_glb(path):
    """(gltf_dict, bin_chunk_bytes). Accepts .glb or .gltf (JSON, bin ignored)."""
    with open(path, "rb") as f:
        head = f.read(12)
        if len(head) >= 4 and struct.unpack("<I", head[:4])[0] != GLB_MAGIC:
            f.seek(0)
            return json.loads(f.read().decode("utf-8")), b""
        magic, version, total = struct.unpack("<III", head)
        if magic != GLB_MAGIC:
            raise ValueError(f"{path}: not a GLB (magic {magic:#x})")
        if version != 2:
            raise ValueError(f"{path}: GLB version {version}, expected 2")
        gltf, blob = None, b""
        while f.tell() < total:
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            clen, ctype = struct.unpack("<II", hdr)
            data = f.read(clen)
            if ctype == CHUNK_JSON:
                gltf = json.loads(data.decode("utf-8"))
            elif ctype == CHUNK_BIN:
                blob = data
        if gltf is None:
            raise ValueError(f"{path}: no JSON chunk")
        return gltf, blob


# ---- helpers ---------------------------------------------------------------------

def _is_white(factor):
    """baseColorFactor absent (spec default [1,1,1,1]) or within eps of white."""
    if factor is None:
        return True
    return all(c >= 1.0 - WHITE_EPS for c in factor[:3])


def _pbr(mat):
    return mat.get("pbrMetallicRoughness") or {}


def _tex_indices(mat):
    """Every texture index a material references, by slot name."""
    p = _pbr(mat)
    slots = {
        "baseColor": p.get("baseColorTexture"),
        "metallicRoughness": p.get("metallicRoughnessTexture"),
        "normal": mat.get("normalTexture"),
        "occlusion": mat.get("occlusionTexture"),
        "emissive": mat.get("emissiveTexture"),
    }
    return {k: v.get("index") for k, v in slots.items() if isinstance(v, dict)}


def _uv_transforms(mat):
    """{slot: [sx, sy, ox, oy, rot]} for every slot carrying KHR_texture_transform.

    Engines support ONE transform per material (three.js takes it from the base
    colour slot), so slots that disagree render mis-tiled against each other —
    fidelity plan C2. Absent means identity.
    """
    p = _pbr(mat)
    slots = {
        "baseColor": p.get("baseColorTexture"),
        "metallicRoughness": p.get("metallicRoughnessTexture"),
        "normal": mat.get("normalTexture"),
        "occlusion": mat.get("occlusionTexture"),
        "emissive": mat.get("emissiveTexture"),
    }
    out = {}
    for name, info in slots.items():
        if not isinstance(info, dict):
            continue
        xf = (info.get("extensions") or {}).get("KHR_texture_transform")
        if not isinstance(xf, dict):
            continue
        scale = xf.get("scale") or [1.0, 1.0]
        offset = xf.get("offset") or [0.0, 0.0]
        out[name] = [round(float(scale[0]), 6), round(float(scale[1]), 6),
                     round(float(offset[0]), 6), round(float(offset[1]), 6),
                     round(float(xf.get("rotation") or 0.0), 6)]
    return out


def _sniff_mime(data):
    """mimeType from magic bytes, for images that declare none."""
    if not data:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:12] == b"\xabKTX 20\xbb\r\n\x1a\n":
        return "image/ktx2"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _image_bytes(gltf, blob, idx):
    """Decoded byte length of image `idx` (bufferView or data: URI), else None."""
    img = (gltf.get("images") or [])[idx]
    bv_idx = img.get("bufferView")
    if bv_idx is not None:
        bv = (gltf.get("bufferViews") or [])[bv_idx]
        return int(bv.get("byteLength") or 0)
    uri = img.get("uri") or ""
    if uri.startswith("data:"):
        try:
            return len(base64.b64decode(uri.split(",", 1)[1]))
        except Exception:
            return None
    return None


def _image_data(gltf, blob, idx):
    """Raw bytes of image `idx` (bufferView or data: URI), or None."""
    try:
        img = (gltf.get("images") or [])[idx]
    except IndexError:
        return None
    bv_idx = img.get("bufferView")
    if bv_idx is not None:
        bv = (gltf.get("bufferViews") or [])[bv_idx]
        off = int(bv.get("byteOffset") or 0)
        length = int(bv.get("byteLength") or 0)
        return blob[off:off + length] or None
    uri = img.get("uri") or ""
    if uri.startswith("data:"):
        try:
            return base64.b64decode(uri.split(",", 1)[1])
        except Exception:
            return None
    return None


def image_size(data):
    """(width, height) from a PNG / JPEG / KTX2 header, else None.

    Pixel count is what decides VRAM, and a GLB never states it — the compressed
    byte length is a poor proxy (a flat 2048 px albedo can be smaller than a
    noisy 256 px one). Pure stdlib header parsing, ~30 lines, no Pillow.
    """
    # Minimum lengths are per FORMAT — a single shared floor either rejects a
    # small valid JPEG or lets a truncated PNG through. struct.error is still
    # caught below as the backstop.
    if not data or len(data) < 4:
        return None
    # PNG: 8-byte signature, then IHDR length+type, then width/height BE uint32
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        if len(data) < 24:
            return None
        try:
            w, h = struct.unpack(">II", data[16:24])
            return (w, h) if w and h else None
        except struct.error:
            return None
    # KTX2: 12-byte identifier, vkFormat, typeSize, then pixelWidth/Height LE
    if data[:12] == b"\xabKTX 20\xbb\r\n\x1a\n":
        if len(data) < 28:
            return None
        try:
            w, h = struct.unpack("<II", data[20:28])
            return (w, h) if w and h else None
        except struct.error:
            return None
    # JPEG: walk the marker chain to the first SOFn (0xC0-0xCF except C4/C8/CC)
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 9 <= n:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            try:
                seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
            except struct.error:
                return None
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                try:
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                except struct.error:
                    return None
                return (w, h) if w and h else None
            i += 2 + seg_len
        return None
    return None


def _prims(gltf):
    """Yield (mesh_index, mesh_name, prim_index, primitive)."""
    for mi, mesh in enumerate(gltf.get("meshes") or []):
        for pi, prim in enumerate(mesh.get("primitives") or []):
            yield mi, mesh.get("name") or f"mesh_{mi}", pi, prim


# ---- what a camera actually submits ---------------------------------------------

def _mat_mul(a, b):
    """4x4 column-major (glTF order) matrix product a*b."""
    out = [0.0] * 16
    for c in range(4):
        for r in range(4):
            out[c * 4 + r] = sum(a[k * 4 + r] * b[c * 4 + k] for k in range(4))
    return out


def _node_matrix(node):
    """Local matrix of a node, from `matrix` or TRS. Column-major, glTF order."""
    m = node.get("matrix")
    if isinstance(m, list) and len(m) == 16:
        return [float(v) for v in m]
    t = node.get("translation") or [0.0, 0.0, 0.0]
    r = node.get("rotation") or [0.0, 0.0, 0.0, 1.0]
    s = node.get("scale") or [1.0, 1.0, 1.0]
    x, y, z, w = (float(v) for v in r)
    # quaternion -> rotation matrix, then scale columns, then translation
    xx, yy, zz = x * x, y * y, z * z
    xy, xz, yz = x * y, x * z, y * z
    wx, wy, wz = w * x, w * y, w * z
    rot = [
        1 - 2 * (yy + zz), 2 * (xy + wz), 2 * (xz - wy), 0.0,
        2 * (xy - wz), 1 - 2 * (xx + zz), 2 * (yz + wx), 0.0,
        2 * (xz + wy), 2 * (yz - wx), 1 - 2 * (xx + yy), 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]
    for c in range(3):
        for r_ in range(3):
            rot[c * 4 + r_] *= float(s[c])
    rot[12], rot[13], rot[14] = float(t[0]), float(t[1]), float(t[2])
    return rot


def _world_matrices(gltf):
    """{node_index: world matrix} by walking every scene's hierarchy."""
    nodes = gltf.get("nodes") or []
    identity = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0]
    out = {}

    def walk(idx, parent, depth=0):
        if idx in out or depth > 64:  # cycle / pathological-depth guard
            return
        world = _mat_mul(parent, _node_matrix(nodes[idx]))
        out[idx] = world
        for child in nodes[idx].get("children") or []:
            if 0 <= child < len(nodes):
                walk(child, world, depth + 1)

    roots = set()
    for scene in gltf.get("scenes") or []:
        for idx in scene.get("nodes") or []:
            roots.add(idx)
    if not roots:
        roots = set(range(len(nodes)))
    for idx in sorted(roots):
        if 0 <= idx < len(nodes):
            walk(idx, identity)
    # Nodes unreachable from any scene are never drawn, so they get no entry.
    return out


def _apply(m, p):
    x, y, z = p
    w = m[3] * x + m[7] * y + m[11] * z + m[15] or 1.0
    return ((m[0] * x + m[4] * y + m[8] * z + m[12]) / w,
            (m[2] * x + m[6] * y + m[10] * z + m[14]) / w)


def visible_draw_calls(gltf, view_radius_m=250.0, cell_size_m=256.0):
    """Worst-case draw calls / triangles a camera can submit in one frame.

    Once geometry is partitioned spatially the FILE total stops being the
    interesting number: a 2.9 km map at 256 m cells holds 74 cells but a driving
    camera with a ~250 m view distance only ever sees a few. What sets frame time
    is the densest window of cells the camera can face, which is what this
    returns. Deliberately pessimistic — an axis-aligned square, not a frustum, so
    it counts geometry behind the camera too.

    Mirrors tools/glb/stats.mjs `visibleDrawCalls` so the Blender-side gate and
    the Node bake step cannot disagree about the number.
    """
    meshes = gltf.get("meshes") or []
    accessors = gltf.get("accessors") or []
    nodes = gltf.get("nodes") or []
    worlds = _world_matrices(gltf)

    grid = {}
    unplaced = 0
    unplaced_tris = 0
    for idx, world in worlds.items():
        mi = nodes[idx].get("mesh")
        if mi is None or not (0 <= mi < len(meshes)):
            continue
        prims = meshes[mi].get("primitives") or []
        calls = len(prims)
        tris = 0
        cx = cz = 0.0
        n = 0
        for prim in prims:
            idx_count = _prim_count(gltf, prim, "indices")
            pos_count = _prim_count(gltf, prim, "POSITION")
            tris += (idx_count or pos_count) // 3
            acc_i = (prim.get("attributes") or {}).get("POSITION")
            if acc_i is None or not (0 <= acc_i < len(accessors)):
                continue
            acc = accessors[acc_i]
            lo, hi = acc.get("min"), acc.get("max")
            if not (isinstance(lo, list) and isinstance(hi, list) and len(lo) >= 3):
                continue
            centre = [(lo[k] + hi[k]) / 2.0 for k in range(3)]
            wx, wz = _apply(world, centre)
            cx += wx
            cz += wz
            n += 1
        if n == 0:
            unplaced += calls
            unplaced_tris += tris
            continue
        key = (int((cx / n) // cell_size_m), int((cz / n) // cell_size_m))
        bin_ = grid.setdefault(key, [0, 0])
        bin_[0] += calls
        bin_[1] += tris

    if not grid:
        return {"visible": unplaced, "visible_triangles": unplaced_tris,
                "cells": 0, "window": 0, "unplaced": unplaced,
                "cell_size_m": cell_size_m, "view_radius_m": view_radius_m}

    # +1 because the camera is not grid-aligned: a 500 m window straddling cell
    # boundaries touches one more cell per axis than 500/cell_size suggests.
    span = int(-(-(2 * view_radius_m) // cell_size_m)) + 1
    ixs = [k[0] for k in grid]
    izs = [k[1] for k in grid]
    worst = worst_tris = 0
    for ix in range(min(ixs) - span, max(ixs) + 1):
        for iz in range(min(izs) - span, max(izs) + 1):
            calls = tris = 0
            for dx in range(span):
                for dz in range(span):
                    bin_ = grid.get((ix + dx, iz + dz))
                    if bin_:
                        calls += bin_[0]
                        tris += bin_[1]
            if calls > worst:
                worst, worst_tris = calls, tris
    return {
        "visible": worst + unplaced,
        "visible_triangles": worst_tris + unplaced_tris,
        "cells": len(grid),
        "window": span,
        "unplaced": unplaced,
        "cell_size_m": cell_size_m,
        "view_radius_m": view_radius_m,
    }


def _prim_count(gltf, prim, key):
    """Element count behind a primitive attribute (or indices), 0 if absent."""
    acc_i = prim.get("indices") if key == "indices" else (prim.get("attributes") or {}).get(key)
    if acc_i is None:
        return 0
    return int((gltf.get("accessors") or [])[acc_i].get("count") or 0)


# ---- report ----------------------------------------------------------------------

def report(gltf, blob=b"", path=""):
    """Structured summary — the shape tests assert against."""
    mats = gltf.get("materials") or []
    images = gltf.get("images") or []

    tri_count = vert_count = 0
    prim_total = 0
    attrs_seen = set()
    prims_missing_uv = []
    prims_missing_normal = []
    prims_unsampleable = []
    mat_usage = {}
    for mi, mname, pi, prim in _prims(gltf):
        prim_total += 1
        a = prim.get("attributes") or {}
        attrs_seen.update(a)
        vert_count += _prim_count(gltf, prim, "POSITION")
        idx = _prim_count(gltf, prim, "indices")
        tri_count += (idx or _prim_count(gltf, prim, "POSITION")) // 3
        m = prim.get("material")
        if "TEXCOORD_0" not in a:
            prims_missing_uv.append(f"{mname}[{pi}]")
            # A textured material with no UV set cannot sample anything: it falls
            # back to baseColorFactor and renders flat. Untextured geometry with
            # no UVs is correct and must not be reported.
            if m is not None and 0 <= m < len(mats) and _tex_indices(mats[m]):
                prims_unsampleable.append(f"{mname}[{pi}]")
        if "NORMAL" not in a:
            prims_missing_normal.append(f"{mname}[{pi}]")
        if m is not None:
            mat_usage.setdefault(m, []).append(f"{mname}[{pi}]")

    mat_rows = []
    for i, m in enumerate(mats):
        p = _pbr(m)
        tex = _tex_indices(m)
        mat_rows.append({
            "index": i,
            "name": m.get("name") or f"material_{i}",
            "baseColorFactor": p.get("baseColorFactor"),
            "white_untextured": "baseColor" not in tex and _is_white(p.get("baseColorFactor")),
            "textures": tex,
            "metallicFactor": p.get("metallicFactor"),
            "roughnessFactor": p.get("roughnessFactor"),
            "emissiveFactor": m.get("emissiveFactor"),
            "alphaMode": m.get("alphaMode", "OPAQUE"),
            "doubleSided": bool(m.get("doubleSided")),
            "used_by": len(mat_usage.get(i, [])),
            "uv_transforms": _uv_transforms(m),
        })

    # Which image each texture points at, so VRAM is counted per IMAGE (shared
    # images must not be billed twice) while rules can still talk about textures.
    img_rows = []
    vram_total = 0.0
    vram_known = True
    for i, im in enumerate(images):
        data = _image_data(gltf, blob, i)
        size = image_size(data)
        mime = im.get("mimeType") or _sniff_mime(data)
        per_px = GPU_BYTES_PER_PX.get(mime, 4.0)
        vram = size[0] * size[1] * per_px * MIP_FACTOR if size else None
        if vram is None:
            vram_known = False
        else:
            vram_total += vram
        img_rows.append({
            "index": i,
            "name": im.get("name") or f"image_{i}",
            "mimeType": mime,
            "bytes": _image_bytes(gltf, blob, i),
            "size": list(size) if size else None,
            "vram_bytes": vram,
        })

    return {
        "file": os.path.basename(path),
        "file_bytes": os.path.getsize(path) if path and os.path.exists(path) else None,
        "generator": (gltf.get("asset") or {}).get("generator"),
        "extensionsUsed": gltf.get("extensionsUsed") or [],
        "counts": {
            "nodes": len(gltf.get("nodes") or []),
            "meshes": len(gltf.get("meshes") or []),
            "primitives": prim_total,
            "materials": len(mats),
            "textures": len(gltf.get("textures") or []),
            "images": len(images),
            "vertices": vert_count,
            "triangles": tri_count,
        },
        "vertex_attributes": sorted(attrs_seen),
        "materials": mat_rows,
        "images": img_rows,
        "primitives_missing_uv": prims_missing_uv,
        "primitives_unsampleable": prims_unsampleable,
        "primitives_missing_normal": prims_missing_normal,
        "image_bytes_total": sum(r["bytes"] or 0 for r in img_rows),
        "texture_vram_mb": vram_total / 1e6,
        "texture_vram_complete": vram_known,
        "visibility": visible_draw_calls(gltf),
    }


# ---- audit -----------------------------------------------------------------------

def role_of_file(path):
    """Bundle role from the filename. Mirrors tools/bake-glb.mjs `roleOf`.

    Role matters because most rules here describe a VISUAL scene. A collider GLB
    is position-only unlit geometry by design: it has no images (F2), no normals
    (F4) and untextured materials (F1), and reporting those as defects is noise
    that buries the real findings. Same for the drivable-surface subset and the
    minimap, which are flat unlit ribbons.
    """
    name = os.path.basename(path or "").lower()
    if "colli" in name:
        return "collider"
    if "surface" in name:
        return "surface"
    if "minimap" in name:
        return "minimap"
    return "scene"


# Rules that only make sense for the lit, textured visual scene.
VISUAL_ONLY = frozenset({"F1", "F2", "F3", "F4", "F5", "F6",
                         "W1", "W3", "W5", "W6", "B2", "B4", "B7"})


def audit(rep, budgets=None, check_budget=True, role=None):
    """[(level, code, message)] — level is 'FAIL' or 'WARN'.

    `role` defaults to inference from the file name; pass it explicitly for a
    document with no path.
    """
    out = []
    mats = rep["materials"]
    white = [m for m in mats if m["white_untextured"]]
    if white and len(white) == len(mats) and mats:
        out.append(("FAIL", "F1", (
            f"ALL {len(mats)} materials are untextured white "
            f"(no baseColorTexture, baseColorFactor ~1,1,1) — the scene will "
            f"render as white geometry. Procedural shader graphs do not "
            f"survive glTF export; they must be baked to images first.")))
    elif white:
        out.append(("FAIL", "F1", (
            f"{len(white)}/{len(mats)} materials are untextured white: "
            + ", ".join(m["name"] for m in white[:8])
            + (" …" if len(white) > 8 else ""))))

    if rep["counts"]["images"] == 0:
        out.append(("FAIL", "F2", (
            "0 images embedded — nothing textured can possibly render. "
            "Check the exporter's material path, not the engine's loader.")))

    # Only a primitive whose OWN material samples a texture is broken. Testing
    # against "some material somewhere is textured" flagged untextured geometry
    # that renders exactly as intended, which buries the real hits.
    unsampleable = rep.get("primitives_unsampleable") or []
    if unsampleable:
        out.append(("FAIL", "F3", (
            f"{len(unsampleable)} primitive(s) use a textured material but carry "
            f"no TEXCOORD_0, so the texture cannot be sampled at all — they fall "
            f"back to baseColorFactor and render as flat untextured surfaces: "
            + ", ".join(unsampleable[:6]))))

    if rep["primitives_missing_normal"]:
        out.append(("FAIL", "F4", (
            f"{len(rep['primitives_missing_normal'])} primitive(s) have no "
            f"NORMAL attribute: " + ", ".join(rep["primitives_missing_normal"][:6]))))

    # --- fidelity: alpha-tested foliage (fidelity plan C9/C11) --------------------
    one_sided_mask = [m for m in mats
                      if m["alphaMode"] == "MASK" and not m["doubleSided"]]
    if one_sided_mask:
        out.append(("FAIL", "F5", (
            f"{len(one_sided_mask)} alphaMode MASK material(s) are not "
            f"doubleSided: " + ", ".join(m["name"] for m in one_sided_mask[:6])
            + ". Crossed foliage cards vanish from one side, which reads in-game "
              "as randomly missing grass as the camera turns.")))

    mismatched = [m for m in mats
                  if len(set(tuple(v) for v in m["uv_transforms"].values())) > 1]
    if mismatched:
        out.append(("FAIL", "F6", (
            f"{len(mismatched)} material(s) have texture slots that disagree on "
            f"KHR_texture_transform: " + ", ".join(m["name"] for m in mismatched[:6])
            + ". Engines apply ONE transform per material, so the normal/ORM maps "
              "tile against the base colour. Make the slots agree, or flatten the "
              "transform into UVs.")))

    blend = [m for m in mats if m["alphaMode"] == "BLEND"]
    if blend:
        out.append(("WARN", "W5", (
            f"{len(blend)} material(s) use alphaMode BLEND: "
            + ", ".join(m["name"] for m in blend[:6])
            + ". BLEND disables depth write — it sorts badly and draws through "
              "buildings. MASK is one draw and correct for cutout foliage/glass.")))

    n_xf = sum(1 for m in mats if m["uv_transforms"])
    if n_xf:
        out.append(("WARN", "W6", (
            f"{n_xf}/{len(mats)} material(s) rely on KHR_texture_transform. A "
            f"loader that ignores it — or supports only one transform per "
            f"material — renders these surfaces as a single stretched texel. "
            f"Flatten it into TEXCOORD_0 (tools/glb/flattenTextureTransform.mjs) "
            f"to remove the dependency AND collapse the material count.")))

    no_normal_map = [m for m in mats if m["textures"] and "normal" not in m["textures"]]
    if no_normal_map:
        out.append(("WARN", "W1", (
            f"{len(no_normal_map)}/{len(mats)} textured material(s) have no normal "
            f"map — surfaces will read flat under a moving sun.")))

    mb = (rep["file_bytes"] or 0) / 1e6
    exts = set(rep["extensionsUsed"])
    if mb > BIG_FILE_MB and not (exts & {"KHR_draco_mesh_compression", "EXT_meshopt_compression"}):
        out.append(("WARN", "W2", (
            f"{mb:.1f} MB with no mesh compression — enable Draco or meshopt "
            f"(typically 4-6x on this geometry).")))
    if rep["counts"]["images"] and "KHR_texture_basisu" not in exts:
        out.append(("WARN", "W3", (
            f"{rep['counts']['images']} texture(s) are PNG/JPEG — they decompress "
            f"to full-size VRAM on load. KTX2/Basis stays compressed on the GPU.")))
    if rep["counts"]["materials"] > MANY_MATERIALS:
        out.append(("WARN", "W4", (
            f"{rep['counts']['materials']} unique materials — each is a draw call "
            f"floor. Atlas or merge for mobile.")))

    if check_budget:
        out.extend(budget_audit(rep, budgets))

    if role is None:
        role = role_of_file(rep.get("file") or "")
    if role != "scene":
        out = [f for f in out if f[1] not in VISUAL_ONLY]
    return out


def budget_audit(rep, budgets=None):
    """The §2 export contract as pass/fail rules. [(level, code, message)]."""
    b = dict(BUDGETS)
    if budgets:
        b.update(budgets)
    out = []
    c = rep["counts"]

    # The budget is on what a camera SUBMITS, not on what the file holds: once
    # geometry is cell-partitioned, most of the file is cells the camera will
    # never see at once. Same metric as tools/glb/stats.mjs.
    vis = rep.get("visibility") or {}
    visible = vis.get("visible", c["primitives"])
    if visible > b["draw_calls"]:
        out.append(("FAIL", "B1", (
            f"~{visible} draw calls visible in the worst-case "
            f"{vis.get('view_radius_m', 250):.0f} m view ({c['primitives']} in the "
            f"file, {vis.get('cells', 0)} cell(s) of {vis.get('cell_size_m', 0):.0f} m) "
            f"> budget {b['draw_calls']} (§2). Merge geometry per (spatial cell, "
            f"material) — city-wide merging cuts draw calls but stops frustum "
            f"culling, so cells are the way (§W2).")))

    if vis.get("unplaced", 0) > b["draw_calls"] / 4:
        out.append(("WARN", "B9", (
            f"{vis['unplaced']} draw call(s) have no derivable position "
            f"(map-wide meshes, or no accessor min/max) — always submitted, never "
            f"culled (§W2).")))

    if c["materials"] > b["materials"]:
        level = "FAIL" if c["materials"] > 4 * b["materials"] else "WARN"
        hint = ""
        if c["images"] and c["materials"] > 4 * c["images"]:
            hint = (f" Only {c['images']} unique image(s) back {c['materials']} "
                    f"materials — the per-object texture transform is what is "
                    f"splitting them (§W1).")
        out.append((level, "B2", (
            f"{c['materials']} materials > budget {b['materials']}.{hint}")))

    visible_tris = vis.get("visible_triangles", c["triangles"])
    if visible_tris > b["triangles"]:
        out.append(("WARN", "B3", (
            f"~{visible_tris:,} triangles visible in the worst-case view "
            f"({c['triangles']:,} in the file) > budget {b['triangles']:,} — needs "
            f"LOD (§W4).")))

    vram = rep.get("texture_vram_mb") or 0.0
    if vram > b["texture_vram_mb"]:
        approx = "" if rep.get("texture_vram_complete", True) else " (partial — some image sizes unreadable)"
        out.append(("FAIL", "B4", (
            f"~{vram:.0f} MB texture VRAM > budget {b['texture_vram_mb']} MB{approx}. "
            f"PNG/JPEG decompress to full RGBA on the GPU, so the FILE SIZE HIDES "
            f"THIS — encode KTX2/Basis (tools/ktx2-encode.mjs) and cap resolution "
            f"per role (§W3).")))

    mb = (rep["file_bytes"] or 0) / 1e6
    if mb > b["file_mb"]:
        out.append(("WARN", "B5", (
            f"{mb:.1f} MB download > budget {b['file_mb']} MB (§2).")))

    tris = c["triangles"]
    if tris > 1000:
        vpt = c["vertices"] / tris
        if vpt > b["verts_per_tri"]:
            out.append(("WARN", "B8", (
                f"{vpt:.2f} vertices per triangle — geometry looks unwelded "
                f"(hard-edged architecture welds to ~1.2; 2.0+ means no welding "
                f"at all). Run weld() before compressing (§W1.4).")))
    return out


# ---- CLI -------------------------------------------------------------------------

def _fmt(rep, findings):
    L = []
    c = rep["counts"]
    mb = (rep["file_bytes"] or 0) / 1e6
    L.append(f"{rep['file']}  —  {mb:.1f} MB   ({rep['generator'] or 'unknown generator'})"
             f"   [{role_of_file(rep.get('file') or '')}]")
    vis = rep.get("visibility") or {}
    L.append(f"  nodes {c['nodes']}  meshes {c['meshes']}  prims {c['primitives']}  "
             f"tris {c['triangles']:,}  verts {c['vertices']:,}")
    if vis.get("cells"):
        L.append(f"  visible worst-case @ {vis['view_radius_m']:.0f} m: "
                 f"{vis['visible']} draw calls, {vis['visible_triangles']:,} tris  "
                 f"({vis['cells']} cell(s) of {vis['cell_size_m']:.0f} m, "
                 f"{vis['window']}x{vis['window']} window)")
    L.append(f"  materials {c['materials']}  textures {c['textures']}  images {c['images']} "
             f"({rep['image_bytes_total'] / 1e6:.1f} MB on disk, "
             f"~{rep.get('texture_vram_mb', 0):.0f} MB resident VRAM"
             f"{'' if rep.get('texture_vram_complete', True) else ', partial'})")
    L.append(f"  vertex attributes: {', '.join(rep['vertex_attributes']) or '(none)'}")
    L.append(f"  extensions: {', '.join(rep['extensionsUsed']) or '(none)'}")

    L.append("")
    L.append("  materials:")
    for m in rep["materials"][:40]:
        slots = ",".join(sorted(m["textures"])) or "-"
        bcf = m["baseColorFactor"]
        col = ("white" if m["white_untextured"]
               else (f"[{','.join(f'{v:.2f}' for v in bcf[:3])}]" if bcf else "tex"))
        flag = "  <-- WHITE" if m["white_untextured"] else ""
        L.append(f"    {m['index']:>3} {m['name'][:34]:<34} base={col:<18} "
                 f"maps={slots:<28} used={m['used_by']}{flag}")
    if len(rep["materials"]) > 40:
        L.append(f"    … {len(rep['materials']) - 40} more")

    L.append("")
    if not findings:
        L.append("  AUDIT: clean")
    for level, code, msg in findings:
        L.append(f"  {level} {code}: {msg}")
    return "\n".join(L)


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    path = args[0]
    gltf, blob = read_glb(path)
    rep = report(gltf, blob, path)
    findings = audit(rep, check_budget="--no-budget" not in argv)
    if "--json" in argv:
        print(json.dumps({"report": rep, "findings": findings}, indent=2))
    else:
        print(_fmt(rep, findings))
    fails = [f for f in findings if f[0] == "FAIL"]
    return 1 if (fails and "--strict" in argv) else 0


# ---- self-test (pure python3 — no bpy, no GLB on disk) ---------------------------

def _selftest():
    import zlib

    def png(w, h):
        """Smallest valid PNG carrying real IHDR dimensions."""
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
        chunk = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr
        chunk += struct.pack(">I", zlib.crc32(b"IHDR" + ihdr) & 0xFFFFFFFF)
        return b"\x89PNG\r\n\x1a\n" + chunk

    def jpeg(w, h):
        """SOI + a SOF0 segment with real dimensions (enough for the parser)."""
        sof = struct.pack(">BHHB", 8, h, w, 3)
        return b"\xff\xd8" + b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof

    # ---- image_size: the input to every VRAM number -------------------------
    assert image_size(png(1024, 512)) == (1024, 512)
    assert image_size(jpeg(2048, 2048)) == (2048, 2048)
    assert image_size(b"\xabKTX 20\xbb\r\n\x1a\n" + b"\x00" * 8
                      + struct.pack("<II", 256, 128)) == (256, 128)
    assert image_size(b"") is None
    assert image_size(b"not an image at all, really") is None
    # a truncated PNG must return None, not raise — one bad texture cannot be
    # allowed to take down the whole export gate
    assert image_size(png(64, 64)[:12]) is None
    assert image_size(b"\xff\xd8\xff\xc0\x00") is None
    assert _sniff_mime(png(4, 4)) == "image/png"
    assert _sniff_mime(jpeg(4, 4)) == "image/jpeg"
    assert _sniff_mime(b"junk") is None

    # ---- node hierarchy -> world matrices -----------------------------------
    gltf_h = {
        "scenes": [{"nodes": [0]}],
        "nodes": [
            {"translation": [10, 0, 20], "children": [1]},
            {"translation": [5, 0, 0]},
        ],
    }
    worlds = _world_matrices(gltf_h)
    assert _apply(worlds[0], (0, 0, 0)) == (10.0, 20.0)
    assert _apply(worlds[1], (0, 0, 0)) == (15.0, 20.0)  # parent transform composes
    # a node not reachable from any scene is never drawn
    assert 2 not in _world_matrices({"scenes": [{"nodes": [0]}],
                                     "nodes": [{}, {}, {}]})
    # a cyclic hierarchy must terminate rather than blow the stack
    _world_matrices({"scenes": [{"nodes": [0]}],
                     "nodes": [{"children": [1]}, {"children": [0]}]})

    def scene(n, spacing, tris_per_prim=2):
        """n single-primitive nodes spaced `spacing` metres apart along +X."""
        verts = tris_per_prim * 3
        return {
            "scenes": [{"nodes": list(range(n))}],
            "nodes": [{"mesh": i, "translation": [i * spacing, 0, 0]}
                      for i in range(n)],
            "meshes": [{"name": f"m{i}", "primitives": [
                {"attributes": {"POSITION": 0, "NORMAL": 1, "TEXCOORD_0": 2},
                 "indices": 3, "material": 0}]} for i in range(n)],
            "accessors": [
                {"count": verts, "min": [0, 0, 0], "max": [1, 1, 1]},
                {"count": verts}, {"count": verts}, {"count": verts},
            ],
            "materials": [{"name": "mat", "pbrMetallicRoughness": {
                "baseColorTexture": {"index": 0}}}],
            "textures": [{"source": 0}],
            "images": [{"mimeType": "image/png"}],
        }

    # ---- visible_draw_calls -------------------------------------------------
    # everything in one place -> everything is visible
    v = visible_draw_calls(scene(40, 1), view_radius_m=250, cell_size_m=256)
    assert v["visible"] == 40, v
    # spread 1 km apart -> a 250 m view sees almost none of it
    v = visible_draw_calls(scene(40, 1000), view_radius_m=250, cell_size_m=256)
    assert v["cells"] == 40 and v["visible"] < 10, v
    # triangles are reported alongside, so the cell-size trade-off is legible
    assert v["visible_triangles"] == v["visible"] * 2
    # a mesh whose accessors carry no min/max cannot be placed, so it is treated
    # as always-submitted rather than silently dropped from the budget
    unplaceable = scene(3, 1)
    for acc in unplaceable["accessors"]:
        acc.pop("min", None)
        acc.pop("max", None)
    v = visible_draw_calls(unplaceable)
    assert v["unplaced"] == 3 and v["visible"] == 3, v

    # ---- report + budget_audit ---------------------------------------------
    g = scene(500, 1)
    rep = report(g, b"", "")
    assert rep["counts"]["primitives"] == 500
    codes = {c for _, c, _ in budget_audit(rep)}
    assert "B1" in codes, codes            # 500 visible draw calls > 400
    spread = report(scene(500, 1000), b"", "")
    assert "B1" not in {c for _, c, _ in budget_audit(spread)}

    # B2 escalates to FAIL only when materials dwarf the images backing them
    many = scene(2, 1)
    many["materials"] = [{"name": f"m{i}"} for i in range(300)]
    b2 = [(lvl, msg) for lvl, c, msg in budget_audit(report(many, b"", ""))
          if c == "B2"]
    assert b2 and b2[0][0] == "FAIL" and "unique image" in b2[0][1]

    # ---- F3: only a TEXTURED material without UVs is broken ----------------
    # The measured case: 182 pitched-roof primitives carried a textured roof
    # material and position-only geometry, so every pitched roof in the city
    # rendered as a flat white slab.
    no_uv = scene(1, 1)
    no_uv["meshes"][0]["primitives"][0]["attributes"] = {"POSITION": 0, "NORMAL": 1}
    assert "F3" in {c for _, c, _ in audit(report(no_uv, b"", ""))}
    # the same geometry with an UNtextured material is correct, not a finding
    no_uv["materials"] = [{"name": "plain"}]
    assert "F3" not in {c for _, c, _ in audit(report(no_uv, b"", ""))}

    # ---- fidelity rules ----------------------------------------------------
    # F5: a one-sided MASK material is invisible from behind (C9)
    foliage = scene(1, 1)
    foliage["materials"] = [{"name": "grass_card", "alphaMode": "MASK",
                             "doubleSided": False,
                             "pbrMetallicRoughness": {
                                 "baseColorTexture": {"index": 0}}}]
    assert "F5" in {c for _, c, _ in audit(report(foliage, b"", ""))}
    foliage["materials"][0]["doubleSided"] = True
    assert "F5" not in {c for _, c, _ in audit(report(foliage, b"", ""))}

    # F6: slots disagreeing on KHR_texture_transform mis-tile (C2)
    xf = scene(1, 1)
    xf["materials"] = [{
        "name": "wall",
        "pbrMetallicRoughness": {"baseColorTexture": {
            "index": 0, "extensions": {"KHR_texture_transform": {"scale": [4, 4]}}}},
        "normalTexture": {
            "index": 0, "extensions": {"KHR_texture_transform": {"scale": [2, 2]}}},
    }]
    codes = {c for _, c, _ in audit(report(xf, b"", ""))}
    assert "F6" in codes and "W6" in codes, codes
    # agreeing slots are fine (W6 still warns about the dependency itself)
    xf["materials"][0]["normalTexture"]["extensions"][
        "KHR_texture_transform"]["scale"] = [4, 4]
    codes = {c for _, c, _ in audit(report(xf, b"", ""))}
    assert "F6" not in codes and "W6" in codes, codes

    # W5: BLEND has no depth write, so it draws through buildings (C11)
    blend = scene(1, 1)
    blend["materials"] = [{"name": "glass", "alphaMode": "BLEND"}]
    assert "W5" in {c for _, c, _ in audit(report(blend, b"", ""))}

    # ---- VRAM: the number the file size hides ------------------------------
    vram = scene(1, 1)
    vram["images"] = [{"mimeType": "image/png", "bufferView": 0}]
    vram["bufferViews"] = [{"byteOffset": 0, "byteLength": None}]
    blob = png(1024, 1024)
    vram["bufferViews"][0]["byteLength"] = len(blob)
    rep = report(vram, blob, "")
    expect = 1024 * 1024 * 4.0 * (4.0 / 3.0) / 1e6
    assert abs(rep["texture_vram_mb"] - expect) < 0.01, rep["texture_vram_mb"]
    assert rep["texture_vram_complete"]
    # 70 such materials x 3 maps is the measured ~1.1 GB shape of the problem
    assert 0.9e3 < 70 * 3 * rep["texture_vram_mb"] < 1.3e3
    # KTX2 is billed at ~1 B/px instead of 4
    ktx = dict(vram)
    ktx["images"] = [{"mimeType": "image/ktx2", "bufferView": 0}]
    assert report(ktx, blob, "")["texture_vram_mb"] < rep["texture_vram_mb"] / 3

    # an unreadable image leaves the total incomplete instead of raising
    broken = dict(vram)
    broken["images"] = [{"mimeType": "image/png", "bufferView": 0}]
    rep_b = report(broken, b"\x89PNG\r\n\x1a\n", "")
    assert not rep_b["texture_vram_complete"]

    # --no-budget suppresses only the budget rules, never the fidelity ones
    assert not {c for _, c, _ in audit(report(scene(500, 1), b"", ""),
                                       check_budget=False) if c.startswith("B")}

    # ---- role: a collider is position-only unlit geometry BY DESIGN ---------
    assert role_of_file("city_collision.glb") == "collider"
    assert role_of_file("/a/b/city_surface.glb") == "surface"
    assert role_of_file("citymap_minimap.glb") == "minimap"
    assert role_of_file("city_scene.glb") == "scene"
    assert role_of_file("") == "scene"

    collider = scene(3, 1)
    collider["materials"] = [{"name": "physics"}]     # untextured -> F1
    collider["images"] = []                            # none        -> F2
    collider["textures"] = []
    for m in collider["meshes"]:                       # position only -> F3/F4
        m["primitives"][0]["attributes"] = {"POSITION": 0}
    as_scene = {c for _, c, _ in audit(report(collider, b"", "city_scene.glb"))}
    assert {"F1", "F2", "F4"} <= as_scene, as_scene
    as_collider = {c for _, c, _ in
                   audit(report(collider, b"", "city_collision.glb"))}
    assert not (as_collider & VISUAL_ONLY), as_collider
    # role never suppresses the draw-call budget: a collider can still be too heavy
    heavy = scene(500, 1)
    assert "B1" in {c for _, c, _ in audit(report(heavy, b"", "city_collision.glb"))}

    print("glbaudit self-test: ALL ASSERTIONS PASSED "
          f"({len(BUDGETS)} budgets, image/world/visibility/fidelity covered)")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:] or len(sys.argv) == 1:
        sys.exit(_selftest())
    sys.exit(main(sys.argv[1:]))
