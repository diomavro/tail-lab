// The shell moved to shell/ (docs/adr/0038 batch 2). RankingStrip.tsx and
// BakeOff.tsx, files open PRs edit, still import ResourceState from here, so
// this re-export stays until batch 3 moves them.
export type { ResourceState } from '../../shared/resourceState'
