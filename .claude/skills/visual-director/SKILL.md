---
name: visual-director
description: Turn a render/screenshot/reference into an approved visual target before touching code. Use whenever the user shares a render or screenshot, asks to "make it look better", or wants visual/material/lighting quality raised.
---

# Visual Director

**The rule: never guess what "better" means.** Produce a concept image, get it approved, and
only then write code. A render arriving in chat is not a licence to start editing shaders.

## 0. Trigger

The user shares a screenshot / render / reference, or says "make it look better", "improve the
visuals", "this looks flat/fake/gamey". Stop before editing. Run this loop instead.

## 1. Analyse the current image

Read the image. Write a short, concrete inventory of what is actually limiting realism —
per subsystem, not vibes:

- **Road surface** — flat albedo? no aggregate/roughness variation? uniform tint?
- **Markings** — too clean, wrong width, missing stop lines / arrows / give-way?
- **Kerbs & pavement** — single flat colour, no joints, no kerb face shading?
- **Junction** — visible seams, z-fighting, wrong fillet radius, missing tactile paving?
- **Buildings** — flat facades, decal-grid windows, no reveals/sills/roof detail?
- **Vegetation** — placeholder blobs, no verge variation?
- **Props** — missing signs, bollards, drains, poles, bins, street furniture?
- **Lighting** — flat ambient, no contact shadows, no sky gradient/GI bounce?

## 2. Write the image-to-image prompt

The prompt must **lock composition and change only appearance**. Always state explicitly what
is preserved, then what improves. Template that worked:

> Keep the exact same camera, geometry, road layout, kerb lines and building footprints.
> Improve only surface realism: `<materials>`, `<markings>`, `<lighting>`, `<vegetation>`, `<props>`.
> Photorealistic architectural visualization.

Prompt discipline learned the hard way:

- Name the preserved things first — camera, layout, footprints, kerb lines. Without this the
  model re-frames or re-plans the street.
- Be specific about *degree*. "damp patches near kerbs" came back as a fully wet, mirror-finish
  road. If you don't want rain, say **"dry surface"**.
- Ask for one coherent lighting condition. Leaving it open invites a weather change you never
  asked for.

## 3. Generate the concept

```bash
set -a; . ./.env; set +a       # loads REPLICATE_API_TOKEN
node tools/concept-image.mjs \
  --in  experiment-blender-plugin/renders/roadsv3-junction-after-driver.png \
  --out experiment-blender-plugin/renders/concepts \
  --tag v1 \
  --prompt "Keep the exact same camera, geometry, road layout and building footprints. ..."
```

- `node` is **not on PATH** in this environment — prepend `C:\Program Files\nodejs`
  (PowerShell: `$env:Path = "C:\Program Files\nodejs;$env:Path"`).
- Default model `--model nano` (`google/nano-banana`) is the right one for this job: it is the
  only one of the two that supports `aspect_ratio: match_input_image`, so the concept comes back
  framed identically to the render. Takes ~10 s.
- `--model grok` (`xai/grok-imagine-image`) is a **second opinion only**. Its aspect enum has no
  match-input option, so it re-frames and the result can't be diffed cleanly against the render.
- Aspect ratio is preserved, **resolution is not** (1200×1200 in → 1024×1024 out). Rescale before
  any pixel-level comparison; never conclude "geometry moved" from a size difference.

Then **read both images** — source and concept — before saying anything about them.

## 4. Ask for approval — hard gate

Show the concept and ask for **Approve / Regenerate / Modify**. Do not continue on silence,
and do not treat "looks nice" as approval to start coding. No code changes before an explicit
approve.

## 5. Diff approved concept vs original, and triage every difference

This is the step that keeps the loop honest. Sort each visible difference into three buckets —
only the first becomes work:

| Bucket | Meaning | Action |
| --- | --- | --- |
| **Implementable** | A real pipeline capability: material, texture, decal, mesh detail, prop, light rig | Becomes a task |
| **Deliberate state** | Weather/time-of-day/wetness the model introduced on its own | Ask the user before adopting — do not bake a rainy road in as the default material |
| **Drift** | Model hallucination: kerb re-shaped, verge deleted, markings shifted, windows re-flowed | Ignore, and say out loud that you're ignoring it |

The smoke test produced all three at once: believable asphalt aggregate + kerb weathering
(implementable), a fully wet road (state), and a deleted grass verge plus subtly re-shaped kerb
(drift). Chasing bucket 3 in code makes the render *worse* while appearing to converge.

## 6. Turn bucket 1 into concrete tasks

Each task names the file and the mechanism — not "make asphalt better":

- materials / shaders → `src/materials/` (needs DOM: canvas textures)
- road profiles, junction surfaces → `experiment-blender-plugin/citybuilder_osm/` (`junction_kit.py` et al)
- procedural textures & decals → generate, don't hand-wave; the concept is a **target, not a texture source**
- props / vegetation → check `asset-library/` and the Sketchfab tools before authoring new assets

Never crop pixels out of the concept and use them as a texture. It is a review target.

## 7. Implement → re-render → compare → repeat

Change one subsystem at a time, re-render the *same camera*, and compare against the approved
concept. Keep going until the render matches. Report what still differs rather than declaring
a match early.

Re-render paths: Blender plugin work → `experiment-blender-plugin/` (see its README);
in-app work → the `verify` skill drives the WebGL app headless.

## Notes

- `REPLICATE_API_TOKEN` lives in `.env` (gitignored). It is also listed in `.env.example`.
- Concepts are review artifacts. Write them to a `concepts/` subfolder next to the renders they
  came from, tagged (`--tag v1`, `v2`, …) so the approval history stays readable.
