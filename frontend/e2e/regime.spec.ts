import { expect, test, type Page } from '@playwright/test'
import { ACCURACY, REGIMES } from './fixtures/putlab'
import { mockPutLabApi } from './fixtures/mock-api'
import { openPanel } from './panel'

// The regime backdrop every verdict is read against.
//
// Two things this guards. The VIX-stretch reading (z-score, close, 20d mean,
// 20d std) had gone missing from the view -- `.vix-panel .tile` in the old
// stylesheet is the fossil of where it used to live. And the bands are VIX
// LEVELS, not realized volatility: calm < 17, elevated 17-28, crisis >= 28. Any
// copy describing them as realized vol is simply wrong.

test.beforeEach(async ({ page }) => {
  await mockPutLabApi(page)
  await page.goto('/')
  await page.getByRole('tab', { name: 'Regime' }).click()
})

test('leads with the regime we are in and the VIX beside it', async ({ page }) => {
  await expect(page.locator('.pl-regime-now')).toHaveText('elevated')
  await expect(page.getByText('VIX 21.4')).toBeVisible()
})

test('defines the bands as VIX levels, never as realized volatility', async ({ page }) => {
  const body = page.getByRole('tabpanel')
  await expect(body).toContainText('calm below 17')
  await expect(body).toContainText('crisis at 28 and above')
  await expect(body).not.toContainText(/realized vol/i)
})

test('restores the VIX stretch reading', async ({ page }) => {
  const stretch = page.getByRole('region', { name: 'VIX stretch' })
  await expect(stretch).toContainText('1.21σ')
  await expect(stretch).toContainText('21.42') // close
  await expect(stretch).toContainText('17.86') // 20d mean
  await expect(stretch).toContainText('2.94') // 20d std
})

test('draws the whole timeline as one strip', async ({ page }) => {
  await expect(page.locator('.pl-regime-strip > span')).toHaveCount(REGIMES.segments.length)
  await expect(page.locator('.pl-regime-axis')).toContainText(REGIMES.segments[0]!.start)
})

test('gives each regime its share, its sessions, and its model residual', async ({ page }) => {
  const cards = page.locator('.pl-regime-card')
  await expect(cards).toHaveCount(3)
  const calm = cards.filter({ hasText: 'calm' })
  await expect(calm).toContainText('53%')
  await expect(calm).toContainText('529 sessions')
  // The residual is positive in calm and negative in crisis -- the sign flip is
  // the finding, so the two must not print with the same sign.
  await expect(calm).toContainText('+2.19%/yr')
  await expect(cards.filter({ hasText: 'crisis' })).toContainText('−1.46%/yr')
})

test('ranks the longest stretches', async ({ page }) => {
  const rows = page.getByRole('table', { name: 'Longest regime stretches' }).locator('tbody tr')
  await expect(rows).toHaveCount(5)
  await expect(rows.first()).toContainText('408')
})

test('the residual names the model it measures', async ({ page }) => {
  await mockPutLabApi(page)
  await page.goto('/')
  await page.getByRole('tab', { name: 'Regime' }).click()
  await expect(page.getByText(/Black–Scholes at the VIX, replicating Cboe’s PPUT/)).toBeVisible()
  // The fixture's PPUT residuals are positive in calm and negative in crisis.
  await expect(page.getByText(/flips sign/)).toBeVisible()
})

test.describe('a residual is shown only for the controls it was measured at', () => {
  // The residuals are the shell's accuracy read, keyed on the rail. For one
  // debounce after a strike change that read still holds the previous
  // strike's answer; the tab shows it as measuring, never under the new rail.
  // Hold the 10% read open so the in-between state stays on screen, and read
  // the panel once, inside the debounce: a retrying assertion would simply
  // wait the old answer out and pass without the guard.
  const rail = (page: Page) => page.getByRole('complementary', { name: 'Position controls' })
  const holdTenPct = (page: Page) =>
    page.route(
      (url) => url.pathname === '/api/putlab/accuracy' && url.searchParams.get('moneyness_pct') === '10',
      () => {},
    )

  test('the previous strike’s residuals and program', async ({ page }) => {
    await holdTenPct(page)
    await expect(openPanel(page).getByText('+2.19%/yr residual')).toBeVisible()
    await expect(openPanel(page)).toContainText('PPUT is the program nearest the strike and tenor')
    await rail(page).getByRole('radiogroup', { name: 'Strike presets' }).getByText('10%').click()
    const text = (await openPanel(page).textContent()) ?? ''
    expect(text).not.toContain('%/yr residual')
    expect(text).not.toContain('PPUT is the program nearest')
    expect(text).toContain('residual: measuring…')
  })

  test('the new strike’s residuals land, and a strike already read shows its own on return', async ({ page }) => {
    await page.route(
      (url) => url.pathname === '/api/putlab/accuracy' && url.searchParams.get('moneyness_pct') === '10',
      (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            ...ACCURACY,
            model: {
              ...ACCURACY.model,
              reference: 'PPUT3M',
              residual_by_regime: { calm: 0.0256, elevated: 0.029, crisis: 0.0289 },
            },
          }),
        }),
    )
    await expect(openPanel(page).getByText('+2.19%/yr residual')).toBeVisible()
    const strikes = rail(page).getByRole('radiogroup', { name: 'Strike presets' })
    await strikes.getByText('10%').click()
    await expect(openPanel(page).getByText('+2.56%/yr residual')).toBeVisible()
    await expect(openPanel(page)).toContainText('PPUT3M is the program nearest the strike and tenor')
    // Back to 5%, read already: its residuals, read once. This cannot see a
    // frame-long "measuring" (React has flushed before the read), so it does
    // not pin shownFor's cache fallback; keyedState.test.ts does.
    await strikes.getByText('5%', { exact: true }).click()
    const text = (await openPanel(page).textContent()) ?? ''
    expect(text).toContain('+2.19%/yr residual')
    expect(text).not.toContain('measuring')
  })

  test('the new strike’s failure is shown, not "measuring" for ever (B1)', async ({ page }) => {
    await page.route(
      (url) => url.pathname === '/api/putlab/accuracy' && url.searchParams.get('moneyness_pct') === '10',
      (route) => route.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"boom"}' }),
    )
    await expect(openPanel(page).getByText('+2.19%/yr residual')).toBeVisible()
    await rail(page).getByRole('radiogroup', { name: 'Strike presets' }).getByText('10%').click()
    await expect(openPanel(page).getByRole('alert')).toContainText('The residuals could not be read:')
    await expect(openPanel(page).getByText('residual not read (request failed)')).toHaveCount(3)
  })

  test('the previous strike’s failure', async ({ page }) => {
    await page.route(
      (url) => url.pathname === '/api/putlab/accuracy' && url.searchParams.get('moneyness_pct') === '5',
      (route) => route.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"boom"}' }),
    )
    await holdTenPct(page)
    // The beforeEach's page read the 5% residuals before this route was set.
    await page.reload()
    await page.getByRole('tab', { name: 'Regime' }).click()
    await expect(openPanel(page).getByRole('alert')).toContainText('The residuals could not be read:')
    await rail(page).getByRole('radiogroup', { name: 'Strike presets' }).getByText('10%').click()
    const text = (await openPanel(page).textContent()) ?? ''
    expect(text).not.toContain('could not be read')
    expect(text).not.toContain('request failed')
    expect(text).toContain('residual: measuring…')
  })
})
