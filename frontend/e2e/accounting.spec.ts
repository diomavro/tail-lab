import { expect, test } from '@playwright/test'
import { mockPutLabApi } from './fixtures/mock-api'
import { openPanel } from './panel'

// README: "Every hedge result says which accounting produced it"
// (docs/adr/0027 §2). One test per surface that shows a put or hedge result,
// so a new surface without a label is the gap a reviewer looks for.

const STANDALONE = 'Accounting: standalone'

for (const tab of ['Workspace', 'Portfolio', 'Bake-off'] as const) {
  test(`${tab} names the standalone accounting`, async ({ page }) => {
    await mockPutLabApi(page)
    await page.goto('/')
    if (tab !== 'Workspace') await page.getByRole('tab', { name: tab }).click()
    // The open tab's own label: the Workspace's stays in the page, hidden, once
    // another tab is open (docs/adr/0038 Decision 4).
    const label = openPanel(page).getByTestId('accounting')
    await expect(label).toHaveCount(1)
    await expect(label).toContainText(STANDALONE)
    await expect(label).toContainText('The Book tab judges hedges.')
  })
}

test('the Book names self-financed in lump sum and contributions, contribution-funded for the model', async ({
  page,
}) => {
  await mockPutLabApi(page)
  await page.goto('/')
  await page.getByRole('tab', { name: 'Book' }).click()
  const label = openPanel(page).getByTestId('accounting')
  await expect(label).toContainText('Accounting: self-financed')
  await page.getByRole('radiogroup', { name: 'Plan' }).getByText('Monthly contributions').click()
  await expect(label).toContainText('Accounting: self-financed')
  await page.getByRole('radiogroup', { name: 'Priced from' }).getByText('Our model').click()
  await expect(label).toContainText('Accounting: contribution-funded')
})
