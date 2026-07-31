#!/usr/bin/env node
// Run every pure-python module self-test in the Blender add-on.
//
// The add-on's standing rule (experiment-blender-plugin/PLAN.md) is that module
// self-tests stay green, but they are individual `python3 <module>.py` entry
// points that nothing runs collectively — so a break is discovered by whoever
// happens to run that one module. This is the collective runner, and it is what
// CI calls.
//
// Only bpy-free modules are listed: the rest cannot run outside Blender.
//
//   npm run test:selftests

import { spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { join } from 'node:path'

const ROOT = 'experiment-blender-plugin/citybuilder_osm'
const MODULES = ['glbaudit', 'bakelib', 'export_game', 'geom', 'pathpolicy', 'waysplit', 'texcache']

function python() {
  for (const cmd of ['python3', 'python', 'py']) {
    const r = spawnSync(cmd, ['--version'], { encoding: 'utf8' })
    if (!r.error && r.status === 0) return cmd
  }
  return null
}

const py = python()
if (!py) {
  console.error('No python interpreter found (tried python3, python, py).')
  process.exit(1)
}

let failed = 0
let skipped = 0
for (const name of MODULES) {
  const path = join(ROOT, `${name}.py`)
  if (!existsSync(path)) {
    console.log(`  SKIP  ${name} (no such module)`)
    skipped++
    continue
  }
  const r = spawnSync(py, [path], { encoding: 'utf8' })
  const out = `${r.stdout || ''}${r.stderr || ''}`.trim()
  const lastLine = out.split('\n').filter(Boolean).pop() || '(no output)'
  if (r.status === 0 && /PASSED|passed|OK/.test(out)) {
    console.log(`  ok    ${name.padEnd(12)} ${lastLine.slice(0, 100)}`)
  } else if (r.status === 0 && !out) {
    console.log(`  SKIP  ${name.padEnd(12)} (module has no self-test)`)
    skipped++
  } else {
    console.log(`  FAIL  ${name.padEnd(12)} exit ${r.status}`)
    console.log(
      out
        .split('\n')
        .slice(-12)
        .map((l) => `        ${l}`)
        .join('\n'),
    )
    failed++
  }
}

const ran = MODULES.length - skipped
console.log(`\n${ran - failed}/${ran} self-test(s) passed${skipped ? `, ${skipped} skipped` : ''}`)
process.exit(failed ? 1 : 0)
