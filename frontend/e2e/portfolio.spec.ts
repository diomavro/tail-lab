import { expect, test, type Page } from '@playwright/test'
import { apiRequests, mockPutLabApi } from './fixtures/mock-api'
import { openPanel } from './panel'

// The basket builder. Behaviour is unchanged from the old Portfolio panel --
// leg add/remove/edit, the fragile-basket loader, Top K -- so what these guard
// is the arithmetic the copy claims and the diversification figure, both of
// which are easy to get subtly wrong while restyling.

test.beforeEach(async ({ page }) => {
  await mockPutLabApi(page)
  await page.goto('/')
  await page.getByRole('tab', { name: 'Portfolio' }).click()
})

test('runs only on an explicit backtest, not on every edit', async ({ page }) => {
  expect(apiRequests(page)).not.toContain('/api/putlab/portfolio')
  await page.getByRole('button', { name: 'Backtest the basket' }).click()
  await expect(openPanel(page).locator('.pl-stats')).toBeVisible()
  expect(apiRequests(page)).toContain('/api/putlab/portfolio')
})

test('says the weight is a share of capital over the whole window', async ({ page }) => {
  // Treating the share as a PER-ROLL figure makes total premium scale with roll
  // count, so a short-tenor leg silently dominates. The note has to say which.
  await expect(page.getByText(/share of total capital over the window/i)).toBeVisible()
  await expect(page.getByText(/notional × share ÷ n_cycles/)).toBeVisible()
})

test('reports diversification as the gap between combined and summed drawdown', async ({ page }) => {
  await page.getByRole('button', { name: 'Backtest the basket' }).click()
  const stats = openPanel(page).locator('.pl-stats')
  await expect(stats.locator('div', { hasText: /^Return on premium/ }).first()).toContainText('−19%')
  await expect(stats.locator('div', { hasText: /^Net P&L/ }).first()).toContainText('−$8,920')
  await expect(stats.locator('div', { hasText: /^Combined bleed/ }).first()).toContainText('−$6,240')
  // -6,240 combined against -9,810 summed = $3,570 of drawdown never taken.
  await expect(stats.locator('div', { hasText: /^Diversification/ }).first()).toContainText('$3,570')
})

test('lists each leg with its own verdict', async ({ page }) => {
  await page.getByRole('button', { name: 'Backtest the basket' }).click()
  const table = page.getByRole('table', { name: 'Basket legs' })
  await expect(table.locator('tbody tr')).toHaveCount(2)
  await expect(table.locator('tbody tr', { hasText: 'Tesla' })).toContainText('confirmed')
  await expect(table.locator('tbody tr', { hasText: 'S&P 500' })).toContainText('failed')
})

test('adds and removes legs, and refuses to remove the last one', async ({ page }) => {
  const legs = page.locator('.pl-leg')
  await expect(legs).toHaveCount(2)
  await page.getByRole('button', { name: 'Add leg' }).click()
  await expect(legs).toHaveCount(3)
  await page.getByRole('button', { name: 'Remove leg' }).first().click()
  await expect(legs).toHaveCount(2)

  await page.getByRole('button', { name: 'Remove leg' }).first().click()
  await expect(legs).toHaveCount(1)
  await expect(page.getByRole('button', { name: 'Remove leg' })).toBeDisabled()
})

/** The legs of the next /api/putlab/portfolio request, as sent. */
function nextBacktestLegs(page: Page): Promise<unknown> {
  return page
    .waitForRequest((r) => new URL(r.url()).pathname === '/api/putlab/portfolio')
    .then((r) => (r.postDataJSON() as { legs: unknown }).legs)
}

const screened = (assets: string[]) =>
  assets.map((asset) => ({ asset, moneyness_pct: 10, tenor_weeks: 4, weight: 1 }))

test('loads the fragile basket from the live screen, and backtests exactly the screened picks', async ({ page }) => {
  const legs = nextBacktestLegs(page)
  await page.getByRole('button', { name: 'Load the fragile basket' }).click()
  // Top 5 of the ranking: TSLA, IWM, XLF, EEM, QQQ, equal-weight at the
  // screen's 10% OOM and 4 weeks -- not the legs the panel held before.
  expect(await legs).toEqual(screened(['tsla', 'iwm', 'xlf', 'eem', 'qqq']))
  await expect(page.locator('.pl-leg')).toHaveCount(5)
  await expect(openPanel(page).locator('.pl-stats')).toBeVisible()
})

test('the basket size picks how many names the screen keeps', async ({ page }) => {
  const panel = openPanel(page)
  await panel.getByRole('radiogroup', { name: 'Basket size' }).getByText('Top 3').click()
  const legs = nextBacktestLegs(page)
  await panel.getByRole('button', { name: 'Load the fragile basket' }).click()
  expect(await legs).toEqual(screened(['tsla', 'iwm', 'xlf']))
  await expect(panel.locator('.pl-leg')).toHaveCount(3)
})

// ---- The two buttons as actions (docs/adr/0038 batch 8).

const isPath = (path: string) => (url: URL) => url.pathname === path

/** Answer `path` with `status` and a FastAPI `detail`, ahead of the mock. */
async function failWith(page: Page, path: string, status: number, detail: string) {
  await page.route(isPath(path), (route) =>
    route.fulfill({ status, contentType: 'application/json', body: JSON.stringify({ detail }) }),
  )
}

/** Hold `path`'s responses until `release()`, then hand them to the mock. */
async function hold(page: Page, path: string): Promise<{ sent: () => number; release: () => void }> {
  let release: () => void = () => {}
  const held = new Promise<void>((r) => (release = r))
  let sent = 0
  page.on('request', (r) => {
    if (new URL(r.url()).pathname === path) sent += 1
  })
  await page.route(isPath(path), async (route) => {
    await held
    await route.fallback()
  })
  return { sent: () => sent, release: () => release() }
}

const openTab = (page: Page, name: string) => page.getByRole('tab', { name, exact: true }).click()

test("a failed backtest shows the server's reason, not a status code", async ({ page }) => {
  await failWith(page, '/api/putlab/portfolio', 422, 'weights must sum to a positive number')
  await page.getByRole('button', { name: 'Backtest the basket' }).click()
  await expect(openPanel(page).getByRole('alert')).toHaveText('weights must sum to a positive number')
  await expect(openPanel(page).locator('.pl-stats')).toHaveCount(0)
})

test("a failed screen shows its message in place of the last result, and keeps the legs", async ({ page }) => {
  const panel = openPanel(page)
  await panel.getByRole('button', { name: 'Backtest the basket' }).click()
  await expect(panel.locator('.pl-stats')).toBeVisible()
  await failWith(page, '/api/putlab/leaderboard', 500, 'boom')

  await panel.getByRole('button', { name: 'Load the fragile basket' }).click()
  // The leaderboard fetcher stays in client.ts until batch 3, which reads no detail.
  await expect(panel.getByRole('alert')).toHaveText('GET /api/putlab/leaderboard failed: 500')
  await expect(panel.locator('.pl-stats')).toHaveCount(0)
  await expect(panel.locator('.pl-leg')).toHaveCount(2)

  // The next backtest clears it.
  await panel.getByRole('button', { name: 'Backtest the basket' }).click()
  await expect(panel.locator('.pl-stats')).toBeVisible()
  await expect(panel.getByRole('alert')).toHaveCount(0)
})

test('a backtest in flight disables both buttons, so it cannot be sent twice', async ({ page }) => {
  const run = await hold(page, '/api/putlab/portfolio')
  const panel = openPanel(page)
  await panel.getByRole('button', { name: 'Backtest the basket' }).click()
  await expect(panel.getByRole('button', { name: 'Backtesting…' })).toBeDisabled()
  await expect(panel.getByRole('button', { name: 'Load the fragile basket' })).toBeDisabled()
  run.release()
  await expect(panel.locator('.pl-stats')).toBeVisible()
  expect(run.sent()).toBe(1)
})

test('a screen in flight disables both buttons, so no backtest starts beside it', async ({ page }) => {
  const screen = await hold(page, '/api/putlab/leaderboard')
  let backtests = 0
  page.on('request', (r) => {
    if (new URL(r.url()).pathname === '/api/putlab/portfolio') backtests += 1
  })
  const panel = openPanel(page)
  await panel.getByRole('button', { name: 'Load the fragile basket' }).click()
  await expect.poll(screen.sent).toBe(1)
  await expect(panel.getByRole('button', { name: 'Screening…' })).toBeDisabled()
  const backtest = panel.getByRole('button', { name: 'Backtest the basket' })
  await expect(backtest).toBeDisabled()
  await backtest.click({ force: true }) // a disabled button fires nothing
  await page.waitForTimeout(300)
  expect(backtests).toBe(0)

  screen.release()
  await expect(panel.locator('.pl-stats')).toBeVisible()
  expect(backtests).toBe(1) // the one the screen started
  expect(screen.sent()).toBe(1)
})

test('a backtest started before a tab switch lands while the tab is hidden', async ({ page }) => {
  const run = await hold(page, '/api/putlab/portfolio')
  const failed: string[] = []
  page.on('requestfailed', (r) => failed.push(new URL(r.url()).pathname))
  await openPanel(page).getByRole('button', { name: 'Backtest the basket' }).click()
  await expect.poll(run.sent).toBe(1)

  await openTab(page, 'Regime')
  await expect(page.getByRole('tab', { name: 'Regime', exact: true })).toHaveAttribute('aria-selected', 'true')
  const answered = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/putlab/portfolio')
  run.release()
  await answered

  await openTab(page, 'Portfolio')
  await expect(openPanel(page).locator('.pl-stats')).toBeVisible()
  expect(failed).not.toContain('/api/putlab/portfolio')
  expect(run.sent()).toBe(1)
})

test('a fragile basket screened before a tab switch is backtested while the tab is hidden', async ({ page }) => {
  // The screen and the backtest it starts are chained on the screen's run,
  // not on an effect, which a hidden tab would not run.
  const screen = await hold(page, '/api/putlab/leaderboard')
  await openPanel(page).getByRole('button', { name: 'Load the fragile basket' }).click()
  await expect.poll(screen.sent).toBe(1)

  await openTab(page, 'Regime')
  await expect(page.getByRole('tab', { name: 'Regime', exact: true })).toHaveAttribute('aria-selected', 'true')
  const backtested = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/putlab/portfolio')
  screen.release()
  await backtested

  await openTab(page, 'Portfolio')
  const panel = openPanel(page)
  await expect(panel.locator('.pl-leg')).toHaveCount(5)
  await expect(panel.locator('.pl-stats')).toBeVisible()
})

test('a backtest still in flight when the rail years change never shows under the new window', async ({ page }) => {
  // The shell keys the Portfolio on the rail's years, so a years change made
  // on another tab mounts a fresh panel, seeded with the new window. The run
  // the old panel started is not aborted (only a newer run aborts a run), so
  // its answer lands after the change: it must land on the old panel's
  // action, never on the new one's.
  const run = await hold(page, '/api/putlab/portfolio')
  await openPanel(page).getByRole('button', { name: 'Backtest the basket' }).click()
  await expect.poll(run.sent).toBe(1)

  await openTab(page, 'Workspace')
  await page
    .getByRole('complementary', { name: 'Position controls' })
    .getByRole('radiogroup', { name: 'Rolled over' })
    .getByText('2y')
    .click()
  await openTab(page, 'Portfolio')
  const panel = openPanel(page)
  await expect(panel.getByLabel('Years')).toHaveValue('2')

  const answered = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/putlab/portfolio')
  run.release()
  await answered
  // Give the answer a chance to render before asserting it did not.
  await expect(panel.getByRole('button', { name: 'Backtest the basket' })).toBeEnabled()
  await page.waitForTimeout(300)
  await expect(panel.locator('.pl-stats')).toHaveCount(0)
  await expect(panel.getByRole('table', { name: 'Basket legs' })).toHaveCount(0)
})
