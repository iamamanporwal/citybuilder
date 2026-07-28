// Image-to-image concept generator for the visual-director workflow.
//
// Takes an existing render and an art-direction prompt, and returns a concept
// image that keeps the render's layout/camera but raises the visual quality.
// The concept is a review target for a human to approve — never a texture
// source and never something to trace geometry from.
//
// Token comes from REPLICATE_API_TOKEN in the environment (loaded from .env).
//
//   node tools/concept-image.mjs --in renders/x.png --prompt "..." [--model nano|grok]
//                                [--out renders/concepts] [--tag name] [--aspect 16:9]
//
// Default model is nano-banana: it accepts `aspect_ratio: match_input_image`,
// so the concept comes back pixel-aligned with the source render and can be
// diffed against it directly. Grok re-frames more aggressively (its aspect
// enum has no match-input option), so it is the second-opinion model only.

import { readFile, writeFile, mkdir } from 'node:fs/promises'
import { basename, extname, join } from 'node:path'

const MODELS = {
  nano: {
    slug: 'google/nano-banana',
    // Array-valued input, and the only model here that can lock the framing.
    // With no --in the array is omitted and the model generates from the prompt
    // alone, which is how texture/poster art gets made (nothing to preserve).
    body: (dataUri, aspect) => ({
      prompt: null, // filled by caller
      ...(dataUri ? { image_input: [dataUri] } : {}),
      aspect_ratio: dataUri ? (aspect ?? 'match_input_image') : (aspect ?? '3:4'),
      output_format: 'png',
    }),
  },
  grok: {
    slug: 'xai/grok-imagine-image',
    // Single string input; `aspect_ratio` is ignored while editing an image.
    body: (dataUri, aspect) => ({
      prompt: null,
      ...(dataUri ? { image: dataUri } : { aspect_ratio: aspect ?? '3:4' }),
    }),
  },
}

function token() {
  const t = process.env.REPLICATE_API_TOKEN
  if (!t) throw new Error('REPLICATE_API_TOKEN not set — `set -a; . ./.env; set +a` first')
  return t
}

function parseArgs(argv) {
  const out = {}
  for (let i = 0; i < argv.length; i += 2) {
    if (!argv[i]?.startsWith('--')) throw new Error(`expected a --flag at "${argv[i]}"`)
    out[argv[i].slice(2)] = argv[i + 1]
  }
  return out
}

const MIME = { '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp' }

async function toDataUri(path) {
  const ext = extname(path).toLowerCase()
  const mime = MIME[ext]
  if (!mime) throw new Error(`unsupported input type "${ext}" (png/jpg/webp only)`)
  const buf = await readFile(path)
  // Replicate accepts data URIs for file inputs, which avoids needing a
  // publicly reachable URL for a local render.
  return `data:${mime};base64,${buf.toString('base64')}`
}

async function api(path, init = {}) {
  const res = await fetch(`https://api.replicate.com/v1${path}`, {
    ...init,
    headers: { Authorization: `Bearer ${token()}`, 'Content-Type': 'application/json', ...init.headers },
  })
  const text = await res.text()
  const data = text ? JSON.parse(text) : {}
  if (!res.ok) throw new Error(`Replicate ${res.status}: ${data.detail ?? text}`)
  return data
}

async function run({ slug, body }) {
  let pred = await api(`/models/${slug}/predictions`, { method: 'POST', body: JSON.stringify({ input: body }) })
  const started = Date.now()
  // Poll rather than using `Prefer: wait` — image edits routinely exceed the
  // 60 s sync ceiling, and a timeout there loses the prediction id.
  while (['starting', 'processing'].includes(pred.status)) {
    if (Date.now() - started > 10 * 60_000) throw new Error(`timed out after 10 min (id ${pred.id})`)
    await new Promise(r => setTimeout(r, 2000))
    pred = await api(`/predictions/${pred.id}`)
    process.stderr.write(`  ${pred.status}…\r`)
  }
  if (pred.status !== 'succeeded') throw new Error(`prediction ${pred.status}: ${pred.error ?? '(no error given)'}`)
  return pred
}

const args = parseArgs(process.argv.slice(2))
const inPath = args.in
const prompt = args.prompt
if (!prompt) {
  console.error('usage: node tools/concept-image.mjs --prompt "<art direction>" [--in <render.png>]')
  console.error('       [--model nano|grok] [--out <dir>] [--tag <name>] [--aspect <ratio>]')
  console.error('  --in  image-to-image: preserves the render being reviewed (concepts)')
  console.error('  omit  text-to-image:  generates flat art (poster/texture libraries)')
  process.exit(2)
}

const model = MODELS[args.model ?? 'nano']
if (!model) throw new Error(`unknown --model "${args.model}" (nano|grok)`)

const outDir = args.out ?? 'renders/concepts'
const tag = args.tag ?? 'concept'
const stem = inPath ? basename(inPath, extname(inPath)) : 'gen'

console.error(`→ ${model.slug}  ${inPath ?? '(text-to-image)'}`)
const body = { ...model.body(inPath ? await toDataUri(inPath) : null, args.aspect), prompt }
const pred = await run({ slug: model.slug, body })
// Both models return a single URL; tolerate the array form defensively.
const url = Array.isArray(pred.output) ? pred.output[0] : pred.output
if (!url) throw new Error('prediction succeeded but returned no image')

const img = await fetch(url)
if (!img.ok) throw new Error(`downloading output: HTTP ${img.status}`)
await mkdir(outDir, { recursive: true })
const outPath = join(outDir, `${stem}--${tag}.png`)
await writeFile(outPath, Buffer.from(await img.arrayBuffer()))

const secs = ((new Date(pred.completed_at) - new Date(pred.created_at)) / 1000).toFixed(1)
console.error(`✓ ${outPath}  (${secs}s, id ${pred.id})`)
console.log(outPath)
