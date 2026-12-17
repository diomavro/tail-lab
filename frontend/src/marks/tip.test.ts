import { describe, expect, test } from 'vitest'
import { placeTip, placeTipTop, TIP_GAP, type Hover } from './tip'

/* The hover tip sits inside the scroller's visible window: a tip outside it is
 * clipped and cannot be scrolled to, and one below the grid grows the
 * scroller. */

/** A cell at x 100-110, y 50-59, in a window 0-400 wide over a grid 200 tall. */
const H: Hover = {
  month: '2023-01',
  oom: 16,
  cellLeft: 100,
  cellRight: 110,
  cellTop: 50,
  cellBottom: 59,
  viewLeft: 0,
  viewRight: 400,
  contentBottom: 200,
}

describe('placeTip', () => {
  test('right of the cell when it fits', () => {
    expect(placeTip(H, 120)).toBe(110 + TIP_GAP)
  })

  test('left of the cell when the right side would overflow the window', () => {
    const h = { ...H, cellLeft: 330, cellRight: 340 }
    expect(placeTip(h, 120)).toBe(330 - TIP_GAP - 120)
  })

  test('clamped inside the window when neither side fits', () => {
    // Left of a cell near the window's left edge would start before it.
    const h = { ...H, cellLeft: 20, cellRight: 30, viewRight: 160 }
    expect(placeTip(h, 130)).toBe(4)
    // A scrolled window: the bounds move with it.
    const scrolled = { ...H, cellLeft: 520, cellRight: 530, viewLeft: 500, viewRight: 660 }
    expect(placeTip(scrolled, 130)).toBe(504)
    // Right of the cell fits, but within 4px of the edge: held 4px inside.
    expect(placeTip({ ...H, cellLeft: 260, cellRight: 270 }, 120)).toBe(400 - 120 - 4)
  })

  test('at the left bound when the window is narrower than the tip', () => {
    expect(placeTip({ ...H, viewRight: 100 }, 120)).toBe(4)
  })
})

describe('placeTipTop', () => {
  test('below the cell when the grid has room', () => {
    expect(placeTipTop(H, 60)).toBe(59 + 4)
  })

  test('above the cell when below would hang past the grid', () => {
    expect(placeTipTop({ ...H, cellTop: 170, cellBottom: 179 }, 60)).toBe(170 - 4 - 60)
  })

  test('never above the grid top', () => {
    expect(placeTipTop({ ...H, cellTop: 20, cellBottom: 29, contentBottom: 60 }, 60)).toBe(0)
  })
})
