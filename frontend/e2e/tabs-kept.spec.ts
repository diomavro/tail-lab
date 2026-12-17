import { expect, test, type Page, type Request } from '@playwright/test'
import { apiRequests, mockPutLabApi } from './fixtures/mock-api'
import { REGIMES } from './fixtures/putlab'
import { openPanel } from './panel'

// The shell keeps every visited tab mounted under React's <Activity>
// (docs/adr/0038 Decision 4, B3), and the market-wide reads report a failure
// instead of loading forever (B1).
//
// What a round trip must keep is the reader's own work: a built Portfolio, a
// Bake-off run, a Book plan. What it must not do is read: a hidden tab keeps
// its state, but the shell's reads still follow the OPEN tab, so a tab out of
// sight never fetches for a control changed elsewhere.

const openTab = (page: Page, name: string) => page.getByRole('tab', { name, exact: true }).click()

/** Leave for another tab and come back, waiting for each to be the open one. */
async function roundTrip(page: Page, from: string, via: string) {
  await openTab(page, via)
  await expect(page.getByRole('tab', { name: via, exact: true })).toHaveAttribute('aria-selected', 'true')
  await openTab(page, from)
  await expect(page.getByRole('tab', { name: from, exact: true })).toHaveAttribute('aria-selected', 'true')
}

const count = (page: Page, path: string) => apiRequests(page).filter((p) => p === path).length

/** Every request to `path`, with its query, from the moment this is called. */
function record(page: Page, path: string): URL[] {
  const seen: URL[] = []
  page.on('request', (r: Request) => {
    const url = new URL(r.url())
    if (url.pathname === path) seen.push(url)
  })
  return seen
}

test.describe('a round trip keeps the tab', () => {
  test.beforeEach(async ({ page }) => {
    await mockPutLabApi(page)
    await page.goto('/')
  })

  test("the Portfolio keeps its legs, its capital and its result, and does not re-run", async ({ page }) => {
    await openTab(page, 'Portfolio')
    const panel = openPanel(page)
    await panel.getByRole('button', { name: 'Add leg' }).click()
    await expect(panel.locator('.pl-leg')).toHaveCount(3)
    await panel.getByLabel('Total capital, $').fill('25000')
    await panel.getByRole('button', { name: 'Backtest the basket' }).click()
    await expect(panel.locator('.pl-stats')).toBeVisible()

    await roundTrip(page, 'Portfolio', 'Regime')

    await expect(panel.locator('.pl-leg')).toHaveCount(3)
    await expect(panel.getByLabel('Total capital, $')).toHaveValue('25000')
    await expect(panel.locator('.pl-stats')).toBeVisible()
    expect(count(page, '/api/putlab/portfolio')).toBe(1)
  })

  test('the Bake-off keeps its basket size and both runs, and re-runs neither', async ({ page }) => {
    const signalRuns = record(page, '/api/putlab/signal-test')
    await openTab(page, 'Bake-off')
    const panel = openPanel(page)
    await panel.getByRole('radiogroup', { name: 'Basket size' }).getByText('Top 8').click()
    await panel.getByRole('button', { name: 'Run the signal test' }).click()
    const runTable = panel.getByRole('table', { name: 'Out-of-sample signal test, run at the rail', exact: true })
    await expect(runTable).toBeVisible()
    await panel.getByRole('button', { name: /In-sample association/ }).click()
    await panel.getByRole('button', { name: 'Run the bake-off' }).click()
    const inSample = panel.getByRole('table', { name: 'In-sample bake-off', exact: true })
    await expect(inSample).toBeVisible()

    await roundTrip(page, 'Bake-off', 'Workspace')

    await expect(panel.getByRole('radiogroup', { name: 'Basket size' }).getByRole('radio', { name: 'Top 8' })).toBeChecked()
    await expect(runTable).toBeVisible()
    await expect(inSample).toBeVisible()
    expect(count(page, '/api/putlab/metric-screen')).toBe(1)
    // The run at the rail is the only signal test with Top 8; the headline's is Top 5.
    expect(signalRuns.filter((u) => u.searchParams.get('top_k') === '8')).toHaveLength(1)
  })

  test('a Bake-off run started before a tab switch lands while the tab is hidden', async ({ page }) => {
    // Hold the run's response until the reader has left the tab. Registered
    // after the mock, so it is asked first, then hands the request on to it.
    let release: () => void = () => {}
    const held = new Promise<void>((r) => (release = r))
    await page.route(
      (url) => url.pathname === '/api/putlab/metric-screen',
      async (route) => {
        await held
        await route.fallback()
      },
    )
    // Counted as the browser sends, not by the mock: the mock sees the request
    // only once it is released.
    const runs = record(page, '/api/putlab/metric-screen')
    const failed: string[] = []
    page.on('requestfailed', (r) => failed.push(new URL(r.url()).pathname))

    await openTab(page, 'Bake-off')
    const panel = openPanel(page)
    await panel.getByRole('button', { name: /In-sample association/ }).click()
    await panel.getByRole('button', { name: 'Run the bake-off' }).click()
    await expect.poll(() => runs.length).toBe(1)

    await openTab(page, 'Regime')
    await expect(openPanel(page)).toContainText('The backdrop')
    const answered = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/putlab/metric-screen')
    release()
    await answered

    await openTab(page, 'Bake-off')
    await expect(panel.getByRole('table', { name: 'In-sample bake-off', exact: true })).toBeVisible()
    expect(failed).not.toContain('/api/putlab/metric-screen')
    expect(runs).toHaveLength(1)
  })

  test("the Book keeps its plan and inputs, and its overlay is read once", async ({ page }) => {
    await openTab(page, 'Book')
    const panel = openPanel(page)
    await panel.getByRole('radiogroup', { name: 'Plan' }).getByText('Monthly contributions').click()
    await panel.getByLabel('Start with $').fill('25000')
    await expect(panel.getByLabel('Start with $')).toHaveValue('25000')

    await roundTrip(page, 'Book', 'Workspace')

    await expect(panel.getByRole('radiogroup', { name: 'Plan' }).getByRole('radio', { name: 'Monthly contributions' })).toBeChecked()
    await expect(panel.getByLabel('Start with $')).toHaveValue('25000')
    expect(count(page, '/api/putlab/hedge-overlay')).toBe(1)
  })

  test('a hidden tab reads nothing for a control changed on another tab', async ({ page }) => {
    const surfaces = record(page, '/api/putlab/surface')
    await openTab(page, 'Surface')
    await expect.poll(() => surfaces.map((u) => u.searchParams.get('asset'))).toEqual(['spy'])

    // Back on the Workspace, pick QQQ: the hidden Surface must not read it.
    await openTab(page, 'Workspace')
    const workspaceRead = page.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/putlab/backtest' && new URL(r.url()).searchParams.get('asset') === 'qqq',
    )
    await page.getByRole('complementary', { name: 'Position controls' }).locator('.pl-list-row', { hasText: 'QQQ' }).click()
    await workspaceRead
    // The Workspace's own read for QQQ has landed, a full debounce after the
    // pick, and the Surface's would have used the same one.
    expect(surfaces.map((u) => u.searchParams.get('asset'))).toEqual(['spy'])

    // Opening it reads the name it now shows.
    await openTab(page, 'Surface')
    await expect.poll(() => surfaces.map((u) => u.searchParams.get('asset'))).toEqual(['spy', 'qqq'])
  })
})

// A view that seeds its own input from a shared control at mount still reads
// that control: kept mounted, it would otherwise open on whatever it saw first.
test.describe('a kept tab still opens on the shared controls', () => {
  test.beforeEach(async ({ page }) => {
    await mockPutLabApi(page)
    await page.goto('/')
  })

  const rail = (page: Page) => page.getByRole('complementary', { name: 'Position controls' })

  test("Marks keeps its own pick on a round trip, opens on the rail's name once that changes, and never reads while hidden", async ({ page }) => {
    const marks = record(page, '/api/putlab/marks')
    const names = () => marks.map((u) => u.searchParams.get('symbol'))
    await openTab(page, 'Marks')
    const name = openPanel(page).getByLabel('Name')
    await expect(name).toHaveValue('spy')
    await name.selectOption('tsla')
    await expect.poll(names).toContain('tsla')

    // Untouched, a round trip keeps the reader's pick.
    await roundTrip(page, 'Marks', 'Regime')
    await expect(name).toHaveValue('tsla')

    // QQQ picked on the Workspace: the hidden Marks reads nothing for it...
    await openTab(page, 'Workspace')
    const workspaceRead = page.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/putlab/backtest' && new URL(r.url()).searchParams.get('asset') === 'qqq',
    )
    await rail(page).locator('.pl-list-row', { hasText: 'QQQ' }).click()
    await workspaceRead
    expect(names()).not.toContain('qqq')

    // ...and opens on it, and reads it, when shown.
    await openTab(page, 'Marks')
    await expect(name).toHaveValue('qqq')
    await expect.poll(names).toContain('qqq')
    await expect(openPanel(page).getByTestId('marks-hero')).toBeVisible()
  })

  test("the Portfolio's window follows a years change made on the Workspace", async ({ page }) => {
    await openTab(page, 'Portfolio')
    const years = openPanel(page).getByLabel('Years')
    await expect(years).toHaveValue('4')
    await roundTrip(page, 'Portfolio', 'Workspace')
    await expect(years).toHaveValue('4')

    await openTab(page, 'Workspace')
    await rail(page).getByRole('radiogroup', { name: 'Rolled over' }).getByText('2y').click()
    await openTab(page, 'Portfolio')
    await expect(years).toHaveValue('2')
  })

  test('a read a tab started is aborted when the tab hides, not left to land out of sight', async ({ page }) => {
    // Marks reads its name through useResource: the tab and its chart are two
    // readers of one request, whose abort is reference-counted. Hiding the tab
    // tears down both subscriptions, and the last to leave aborts it, so this
    // also proves the count reaches zero when a whole tab hides. Every read is
    // counted, not just one, so the test holds whether or not StrictMode's
    // double mount starts (and aborts) a read of its own.
    const isMarks = (r: Request) => new URL(r.url()).pathname === '/api/putlab/marks'
    const started: Request[] = []
    const failed: Request[] = []
    page.on('request', (r) => isMarks(r) && started.push(r))
    page.on('requestfailed', (r) => isMarks(r) && failed.push(r))
    await page.route('**/api/putlab/marks?*', () => {
      // Never answered: only the page can end it.
    })
    await openTab(page, 'Marks')
    await expect.poll(() => started.length - failed.length).toBe(1)
    await openTab(page, 'Regime')
    await expect.poll(() => started.filter((r) => !failed.includes(r)).length).toBe(0)
  })
})

test("an ⓘ's dialog does not float over the next tab, and is closed on return", async ({ page }) => {
  // The dialog is portaled out of its table so no scroller clips it. Leaving
  // by keyboard (arrows on the tab list) never sends the mousedown that closes
  // it, and the tab it came from stays mounted, hidden.
  await mockPutLabApi(page)
  await page.goto('/')
  await openTab(page, 'Bake-off')
  const info = openPanel(page).locator('button.pl-concept').first()
  await info.click()
  await expect(page.getByRole('dialog')).toBeVisible()

  await page.getByRole('tab', { name: 'Bake-off', exact: true }).focus()
  await page.keyboard.press('ArrowRight')
  await expect(page.getByRole('tab', { name: 'Regime', exact: true })).toHaveAttribute('aria-selected', 'true')
  // Hidden in the same commit as the switch, read once, not retried: a close
  // queued on hide lands about a second later (React runs a hidden tab's
  // updates at idle priority), and a retrying assertion would wait for it.
  expect(await page.locator('.pl-concept-pop').isVisible()).toBe(false)
  await expect(page.getByRole('dialog')).toHaveCount(0)

  await page.keyboard.press('ArrowLeft')
  await expect(page.getByRole('tab', { name: 'Bake-off', exact: true })).toHaveAttribute('aria-selected', 'true')
  await expect(info).toHaveAttribute('aria-expanded', 'false')
  await expect(page.locator('.pl-concept-pop')).toHaveCount(0)
})

test.describe('the market-wide reads say when they fail (B1)', () => {
  test('a failed regimes read is an error on the Regime tab, not a "Loading" that never ends', async ({ page }) => {
    await mockPutLabApi(page, { fail: ['/api/putlab/regimes'] })
    await page.goto('/')
    await openTab(page, 'Regime')
    await expect(openPanel(page).getByRole('alert')).toHaveText(
      // The server's own reason (the mock's detail), since batch 6 put the read on api/http.ts.
      'The regime timeline could not be read: boom. Reload the page to try again.',
    )
    await expect(openPanel(page)).not.toContainText('Loading the regime timeline')
    // The dateline leaves out what it could not read; the VIX it did read stays.
    const dateline = page.locator('.pl-dateline')
    await expect(dateline).toContainText('VIX')
    await expect(dateline).not.toContainText('Regime')
  })

  test('a regimes read the server has no answer for (404) says so too', async ({ page }) => {
    await mockPutLabApi(page, { noData: ['/api/putlab/regimes'] })
    await page.goto('/')
    await openTab(page, 'Regime')
    await expect(openPanel(page).getByRole('alert')).toHaveText(
      'The regime timeline could not be read: no data. Reload the page to try again.',
    )
  })

  test('an empty history says it is empty', async ({ page }) => {
    await mockPutLabApi(page)
    await page.route(
      (url) => url.pathname === '/api/putlab/regimes',
      (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ ...REGIMES, segments: [], day_counts: {} }),
        }),
    )
    await page.goto('/')
    await openTab(page, 'Regime')
    await expect(openPanel(page).getByRole('status')).toHaveText(
      `No regime history as of ${REGIMES.as_of}: the timeline has no sessions to show.`,
    )
  })

  test('a failed universe read leaves the rail on its built-in names', async ({ page }) => {
    await mockPutLabApi(page, { fail: ['/api/putlab/universe'] })
    await page.goto('/')
    const rows = page.getByRole('complementary', { name: 'Position controls' }).locator('.pl-list-row')
    await expect(rows).toHaveCount(6)
    await expect(rows.filter({ hasText: 'GLD' })).toContainText('Gold (GLD)')
  })
})
