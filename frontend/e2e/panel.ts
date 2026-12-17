import type { Locator, Page } from '@playwright/test'

/** The open tab's panel: where every locator for tab content starts
 *  (docs/adr/0038 Decision 4).
 *
 *  The shell keeps each visited tab mounted under React's <Activity>, hidden
 *  with display:none. CSS, text, label and test-id locators still match
 *  inside a hidden tab, so a locator on `page` can find the Workspace's copy
 *  of something after another tab was opened (and a `.first()` picks it
 *  silently). getByRole skips hidden elements, so this finds exactly the open
 *  tab's panel.
 *
 *  Chrome outside the panels (masthead, dateline, tab list, rail, footer) is
 *  still found on `page`, and so are ConceptInfo's tooltip and dialog: they
 *  are portaled into the open panel (the body from the rail) and hide with it. */
export function openPanel(page: Page): Locator {
  return page.getByRole('tabpanel')
}
