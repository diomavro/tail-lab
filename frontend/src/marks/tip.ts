/* Where the Marks grid's hover tip goes, with no React: MarksChart measures the
 * cell, the scroller and the tip, and these place it. tip.test.ts pins them. */

export interface Hover {
  month: string
  oom: number
  /** The cell's edges and the visible window, in the wrapper's scroll
   *  coordinates (pixels), read off the cell's own box on hover. */
  cellLeft: number
  cellRight: number
  cellTop: number
  cellBottom: number
  viewLeft: number
  viewRight: number
  /** The grid's own bottom edge: a tip below it would grow the scroller. */
  contentBottom: number
}

export const TIP_GAP = 8

/** Where the tip's left edge goes: right of the cell if it fits in the
 *  visible window, else left of it, and always clamped inside the window --
 *  a tip outside it is clipped by the scroller and cannot be scrolled to. */
export function placeTip(h: Hover, tipWidth: number): number {
  const right = h.cellRight + TIP_GAP
  const left = h.cellLeft - TIP_GAP - tipWidth
  const preferred = right + tipWidth <= h.viewRight ? right : left
  const lo = h.viewLeft + 4
  const hi = h.viewRight - tipWidth - 4
  return hi < lo ? lo : Math.min(Math.max(preferred, lo), hi)
}

/** Below the cell, unless that hangs past the grid -- then above it. */
export function placeTipTop(h: Hover, tipHeight: number): number {
  const below = h.cellBottom + 4
  return below + tipHeight <= h.contentBottom ? below : Math.max(0, h.cellTop - 4 - tipHeight)
}
