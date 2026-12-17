/* The state of one of the shell's cached reads (backtest, sweep, accuracy, ...),
 * as the shell passes it to the views. Split per resource so the tape and stats
 * render the moment the backtest resolves, even while the slower sweep loads.
 *
 * In shared/ so a moved surface can take it as a prop without importing shell/
 * (docs/adr/0038 Decision 2). It goes in batch 11, with the shell's last
 * cached read; a new read uses shared/resource.ts's ReadState instead. */
export type ResourceState<T> =
  | { status: 'loading' }
  | { status: 'no-data' }
  | { status: 'error'; message: string }
  | { status: 'ready'; data: T }
