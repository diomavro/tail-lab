import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join, normalize } from 'node:path/posix'
import { fileURLToPath } from 'node:url'
import { describe, expect, test } from 'vitest'

/* The frontend's import graph, enforced (docs/adr/0038 Decision 3).
 *
 *   1. A call to the global `fetch` appears only in api/http.ts.
 *   2. api/ imports nothing outside api/.
 *   3. A surface folder imports api/, shared/ and content/, never another
 *      surface folder or shell/. Only shell/ imports surface folders.
 *   4. shared/ imports no surface folder and not shell/.
 *   5. A .tsx file imports only types from api/.
 *
 * The rules govern the app's source, not its tests: a *.test.ts file is not in
 * the bundle, may name `fetch` in a fake, and holds planted sources (this one
 * does) that would otherwise read as its own imports.
 *
 * Migration clause, until ADR 0038's last batch deletes components/: the rules
 * do not apply inside components/ (the unmigrated remainder), and a migrated
 * folder may import from it only the shared leaves that have not reached
 * shared/ yet (SHARED_LEAVES), plus, for shell/ alone, any view whose surface
 * has not moved (components/putlab/views/). The root entry files (App.tsx,
 * main.tsx) are held to the same: App.tsx renders the shell from shell/ since
 * batch 2. Until batch 3, api/client.ts is exempt from rule 1.
 *
 * The test-file exemption is wider than the ADR's (which names rule 1 only):
 * api/http.test.ts imports vitest, which rule 2 read literally forbids, and
 * this file's planted `import('./book/V')` would read as its own import.
 *
 * `violations` is pure over a { path: source } map, so each rule is tested on
 * a planted tree below as well as run over the real one.
 */

/** The surface folders: ADR 0021 §3's closed list, plus the Portfolio's and the
 *  Glossary's tab ids (ADR 0038 Decision 3, "Folder names"). */
export const SURFACES = [
  'screen',
  'tape',
  'bake-off',
  'regime',
  'marks',
  'surface',
  'book',
  'pitch',
  'portfolio',
  'glossary',
] as const

/** The leaves still under components/ that ADR 0038 sends to shared/ in batch
 *  3 (batch 2 moved chart, ChartLabels, StatK, preregistered, provenance and
 *  regimeColors). A migrated folder may import these, and nothing else, from
 *  components/. */
export const SHARED_LEAVES = ['format', 'Th', 'ConceptInfo', 'signalWording', 'StandaloneNote', 'types'].map((leaf) => `components/putlab/${leaf}`)

const FETCH_CALL = /(?<![\w.])fetch\(/

interface Import {
  /** src-relative, extension stripped; null for a package import. */
  target: string | null
  spec: string
  typeOnly: boolean
}

const STATIC = /(?:^|[\n;])\s*(import|export)\s+([^'";]*?)\s*from\s*['"]([^'"]+)['"]/g
const BARE = /(?:^|[\n;])\s*import\s*['"]([^'"]+)['"]/g
const DYNAMIC = /\bimport\(\s*['"]([^'"]+)['"]\s*\)/g

function isTypeOnly(clause: string): boolean {
  if (/^type\b/.test(clause)) return true
  const braces = /^\{([\s\S]*)\}$/.exec(clause.trim())
  if (!braces) return false // a default or namespace import is a value
  const names = braces[1]!
    .split(',')
    .map((s) => s.trim())
    .filter((s) => s !== '')
  return names.length > 0 && names.every((s) => s.startsWith('type '))
}

function resolve(from: string, spec: string): string | null {
  if (!spec.startsWith('.')) return null
  return normalize(join(dirname(from), spec)).replace(/\.(tsx?|css|json)$/, '')
}

export function importsOf(path: string, src: string): Import[] {
  const out: Import[] = []
  for (const m of src.matchAll(STATIC)) {
    const spec = m[3]!
    out.push({ spec, target: resolve(path, spec), typeOnly: isTypeOnly(m[2]!) })
  }
  for (const m of src.matchAll(BARE)) out.push({ spec: m[1]!, target: resolve(path, m[1]!), typeOnly: false })
  for (const m of src.matchAll(DYNAMIC)) out.push({ spec: m[1]!, target: resolve(path, m[1]!), typeOnly: false })
  return out
}

const FOLDERS: readonly string[] = ['api', 'shared', 'shell', 'content', 'components', ...SURFACES]
/** The top folder of a src-relative path, '' for a root file. A bare folder
 *  (`'../shell'`, an index import) is that folder, not a root file. */
const top = (path: string): string => {
  const seg = path.split('/')[0]!
  return path.includes('/') || FOLDERS.includes(seg) ? seg : ''
}
const isSurface = (folder: string): boolean => (SURFACES as readonly string[]).includes(folder)
const SHELL_VIEWS = 'components/putlab/views/'

/** What is wrong with the tree, one readable line per offence. */
export function violations(files: Record<string, string>): string[] {
  const found: string[] = []
  for (const [path, src] of Object.entries(files)) {
    const folder = top(path)
    if (folder === 'components') continue // the unmigrated remainder (migration clause)
    if (path.endsWith('.test.ts')) continue // not in the bundle

    // Rule 1.
    if (path !== 'api/http.ts' && path !== 'api/client.ts' && FETCH_CALL.test(src)) {
      found.push(`${path}: calls fetch( outside api/http.ts (rule 1)`)
    }

    for (const imp of importsOf(path, src)) {
      const to = imp.target === null ? null : top(imp.target)
      const at = `${path}: imports '${imp.spec}'`

      // Rule 2.
      if (folder === 'api' && to !== 'api') found.push(`${at}; api/ imports only api/ (rule 2)`)
      if (to === null) continue

      // Migration clause: from components/, only the shared leaves (and, for shell/, the views).
      const allowed =
        SHARED_LEAVES.includes(imp.target!) || (folder === 'shell' && imp.target!.startsWith(SHELL_VIEWS))
      if (to === 'components' && !allowed) {
        found.push(`${at}; only shared leaves may be imported from components/ (migration clause)`)
      }
      // Rule 3.
      if (isSurface(folder) && !['api', 'shared', 'content', 'components', folder].includes(to)) {
        found.push(`${at}; a surface imports api/, shared/ and content/ only (rule 3)`)
      }
      // (A surface importing another is caught above, api/ by rule 2, shared/ by rule 4.)
      if (isSurface(to) && !isSurface(folder) && !['shell', 'api', 'shared'].includes(folder)) {
        found.push(`${at}; only shell/ imports a surface folder (rule 3)`)
      }
      // Rule 4.
      if (folder === 'shared' && (isSurface(to) || to === 'shell')) {
        found.push(`${at}; shared/ imports no surface and not shell/ (rule 4)`)
      }
      // Rule 5.
      if (path.endsWith('.tsx') && to === 'api' && !imp.typeOnly) {
        found.push(`${at}; a .tsx imports only types from api/ (rule 5)`)
      }
    }
  }
  return found
}

const SRC = fileURLToPath(new URL('.', import.meta.url))

function readTree(): Record<string, string> {
  const files: Record<string, string> = {}
  for (const entry of readdirSync(SRC, { recursive: true, encoding: 'utf8' })) {
    if (!/\.tsx?$/.test(entry)) continue
    files[entry.split('\\').join('/')] = readFileSync(join(SRC, entry), 'utf8')
  }
  return files
}

describe('the real tree', () => {
  const files = readTree()

  test('is read at all, so the rules cannot pass vacuously', () => {
    const paths = Object.keys(files)
    expect(paths).toContain('api/http.ts')
    expect(paths).toContain('book/OverlayView.tsx')
    expect(paths).toContain('shared/resource.ts')
    expect(paths).toContain('regime/RegimeView.tsx')
    expect(paths).toContain('shell/PutLab.tsx')
    expect(paths).toContain('marks/MarksChart.tsx')
    expect(paths).toContain('surface/SurfaceView.tsx')
    expect(paths).toContain('pitch/PitchView.tsx')
    expect(paths).toContain('glossary/GlossaryView.tsx')
    expect(paths).toContain('portfolio/Portfolio.tsx')
    expect(paths).toContain('portfolio/actions.ts')
    // Each migrated folder's imports are seen: the parser finds the Book's, the Regime's, the Marks', the Surface's, the Pitch's, the Glossary's, the Portfolio's and the shell's.
    expect(importsOf('book/OverlayView.tsx', files['book/OverlayView.tsx']!).length).toBeGreaterThan(3)
    expect(importsOf('regime/RegimeView.tsx', files['regime/RegimeView.tsx']!).length).toBeGreaterThan(8)
    expect(importsOf('marks/MarksChart.tsx', files['marks/MarksChart.tsx']!).length).toBeGreaterThan(8)
    expect(importsOf('surface/SurfaceView.tsx', files['surface/SurfaceView.tsx']!).length).toBeGreaterThan(8)
    expect(importsOf('pitch/PitchView.tsx', files['pitch/PitchView.tsx']!).length).toBeGreaterThan(4)
    expect(importsOf('glossary/GlossaryView.tsx', files['glossary/GlossaryView.tsx']!).length).toBeGreaterThan(1)
    expect(importsOf('portfolio/Portfolio.tsx', files['portfolio/Portfolio.tsx']!).length).toBeGreaterThan(10)
    // The Portfolio's runs: a .ts module, so its value imports from api/ are legal there.
    expect(importsOf('portfolio/actions.ts', files['portfolio/actions.ts']!).filter((i) => i.target?.startsWith('api/') && !i.typeOnly)).toHaveLength(2)
    expect(importsOf('shell/PutLab.tsx', files['shell/PutLab.tsx']!).length).toBeGreaterThan(8)
  })

  test('keeps the import graph', () => {
    expect(violations(files)).toEqual([])
  })
})

// ---- Each rule on a planted tree: a rule that cannot go red is not a rule.

describe('test files are outside the rules', () => {
  test('a test may import its runner, node and any folder, and fake fetch', () => {
    expect(
      violations({
        'api/http.test.ts': "import { test } from 'vitest'\nimport { x } from '../book/x'\nfetch('/x')",
        'shared/a.test.ts': "import { x } from '../shell/x'",
      }),
    ).toEqual([])
  })
  test('but a .test.tsx is not a test file here, and keeps the rules', () => {
    expect(violations({ 'book/A.test.tsx': "import { fetchX } from '../api/book'" })).toHaveLength(1)
  })
})

describe('rule 1: fetch only in api/http.ts', () => {
  test('a global fetch call elsewhere is caught', () => {
    expect(violations({ 'shared/x.ts': "export const f = () => fetch('/api/x')" })).toHaveLength(1)
    expect(violations({ 'book/x.tsx': "const r = await fetch('/api/x')" })).toHaveLength(1)
  })
  test('http.ts, a test file, a property and a method call pass', () => {
    expect(
      violations({
        'api/http.ts': "export const g = () => fetch('/api/x')",
        'book/r.ts': 'export const r = defineResource({ fetch: (p, s) => get(p, s) })\nr.fetch(1)\nwindow.fetch',
      }),
    ).toEqual([])
  })
  test('client.ts and components/ are exempt until their batches', () => {
    expect(
      violations({ 'api/client.ts': "fetch('/a')", 'components/putlab/X.tsx': "fetch('/a')" }),
    ).toEqual([])
  })
})

describe('rule 2: api/ imports only api/', () => {
  test('a relative import out of api/ is caught, and so is a package', () => {
    expect(violations({ 'api/book.ts': "import { fmt } from '../shared/format'" })).toHaveLength(1)
    expect(violations({ 'api/book.ts': "import { useState } from 'react'" })).toHaveLength(1)
    expect(violations({ 'api/book.ts': "import '../shared/side-effect'" })).toHaveLength(1) // a bare import too
  })
  test('an import within api/ passes', () => {
    expect(violations({ 'api/book.ts': "import { getJson } from './http'" })).toEqual([])
  })
})

describe('rule 3: a surface imports api/, shared/, content/; only shell/ imports a surface', () => {
  test('a surface importing another surface, or shell/, is caught', () => {
    expect(violations({ 'book/A.ts': "import { x } from '../marks/x'" })).toHaveLength(1)
    expect(violations({ 'book/A.ts': "import { x } from '../shell/x'" })).toHaveLength(1)
    expect(violations({ 'book/A.ts': "import { x } from '../main'" })).toHaveLength(1)
  })
  test('a root file importing a surface is caught; shell/ may', () => {
    expect(violations({ 'App.tsx': "import { V } from './book/V'" })).toHaveLength(1)
    expect(violations({ 'App.tsx': "const V = lazy(() => import('./book/V'))" })).toHaveLength(1) // a lazy chunk too
    expect(violations({ 'content/c.ts': "import { V } from '../book/V'" })).toHaveLength(1)
    expect(violations({ 'shell/S.tsx': "const V = lazy(() => import('../book/V'))" })).toEqual([])
  })
  test("the Portfolio may import the book router's module, api/book, but not the Book's surface folder", () => {
    // ADR 0037 puts `portfolio` in the `book` router, so the two surfaces share an api/ module and nothing else.
    expect(violations({ 'portfolio/actions.ts': "import { fetchPortfolio } from '../api/book'" })).toEqual([])
    expect(violations({ 'portfolio/actions.ts': "import { x } from '../book/resources'" })).toHaveLength(1)
    // ...and, as a surface, it may not import shell/ either.
    expect(violations({ 'portfolio/Portfolio.tsx': "import { RAIL } from '../shell/rail'" })).toHaveLength(1)
  })
  test('a surface importing its own folder, api types, shared/ and content/ passes', () => {
    expect(
      violations({
        'book/A.tsx':
          "import type { R } from '../api/book'\nimport { B } from './B'\nimport { u } from '../shared/useResource'\nimport { c } from '../content/concepts'",
      }),
    ).toEqual([])
  })
})

describe('migration clause: from components/, shared leaves only', () => {
  test('a shared leaf passes', () => {
    expect(violations({ 'book/A.tsx': "import { fmtFixed } from '../components/putlab/format'" })).toEqual([])
  })
  test('a view is caught in a surface and in shared/, but shell/ may import it', () => {
    expect(violations({ 'book/A.tsx': "import { V } from '../components/putlab/views/RegimeView'" })).toHaveLength(1)
    expect(violations({ 'shared/a.ts': "import { V } from '../components/putlab/PutLab'" })).toHaveLength(1)
    expect(violations({ 'shell/S.tsx': "import { V } from '../components/putlab/views/WorkspaceView'" })).toEqual([])
  })
  test('a root file is held to the shared leaves too: the shell left components/ in batch 2', () => {
    expect(violations({ 'App.tsx': "import { PutLab } from './components/putlab/PutLab'" })).toHaveLength(1)
    expect(violations({ 'App.tsx': "import { PutLab } from './shell/PutLab'" })).toEqual([])
  })
  test('a leaf batch 2 moved to shared/ is no longer importable from components/', () => {
    expect(violations({ 'book/A.tsx': "import { StatK } from '../components/putlab/StatK'" })).toHaveLength(1)
  })
  test('shell/ may import a leaf or a view, and nothing else, from components/', () => {
    expect(violations({ 'shell/S.tsx': "import { fmtPrice } from '../components/putlab/format'" })).toEqual([])
    expect(violations({ 'shell/S.tsx': "import { RankingStrip } from '../components/putlab/RankingStrip'" })).toHaveLength(1)
  })
})

describe('a bare folder (an index import) is that folder', () => {
  test('a surface importing ../shell or another surface by folder is caught', () => {
    expect(violations({ 'book/A.ts': "import { x } from '../shell'" })).toHaveLength(1)
    expect(violations({ 'book/A.ts': "import { x } from '../marks'" })).toHaveLength(1)
  })
  test('a root file importing ./book is caught; shared/ importing ../shell is caught', () => {
    expect(violations({ 'App.tsx': "import { x } from './book'" })).toHaveLength(1)
    expect(violations({ 'shared/a.ts': "import { x } from '../shell'" })).toHaveLength(1)
  })
  test("a .tsx importing a value from '../api' is caught under rule 5", () => {
    expect(violations({ 'book/A.tsx': "import { fetchX } from '../api'" })).toEqual([
      "book/A.tsx: imports '../api'; a .tsx imports only types from api/ (rule 5)",
    ])
  })
  test('a root file is still a root file', () => {
    expect(violations({ 'book/A.ts': "import { x } from '../main'" })).toHaveLength(1)
  })
})

describe('rule 4: shared/ imports no surface and not shell/', () => {
  test('both are caught', () => {
    expect(violations({ 'shared/a.ts': "import { x } from '../book/x'" })).toHaveLength(1)
    expect(violations({ 'shared/a.ts': "import { x } from '../shell/x'" })).toHaveLength(1)
  })
  test('api/ and shared/ pass', () => {
    expect(
      violations({ 'shared/a.ts': "import { ApiError } from '../api/http'\nimport { b } from './b'" }),
    ).toEqual([])
  })
})

describe('rule 5: a .tsx imports only types from api/', () => {
  test('a value import is caught, a mixed one too', () => {
    expect(violations({ 'book/A.tsx': "import { fetchX } from '../api/book'" })).toHaveLength(1)
    expect(violations({ 'book/A.tsx': "import { fetchX, type X } from '../api/book'" })).toHaveLength(1)
    expect(violations({ 'book/A.tsx': "import * as api from '../api/book'" })).toHaveLength(1)
    expect(violations({ 'book/A.tsx': "export { fetchX } from '../api/book'" })).toHaveLength(1)
  })
  test('type-only imports, in both spellings and across lines, pass; a .ts may import values', () => {
    expect(
      violations({
        'book/A.tsx': "import type { X } from '../api/book'\nimport {\n  type Y,\n  type Z,\n} from '../api/book'",
        'book/r.ts': "import { fetchX } from '../api/book'",
      }),
    ).toEqual([])
  })
})
