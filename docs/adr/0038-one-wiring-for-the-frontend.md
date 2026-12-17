# 38. One wiring for the frontend: one HTTP helper, one read hook, a folder per surface, visited tabs kept

Date: 2026-12-17

## Status

**Accepted.** It is the frontend half of the upgrade `docs/adr/0037` started
for the backend. Dio made three decisions on 2026-12-16, recorded here as
decided:

1. **Add Vitest,** in node mode for pure modules, with an
   `architecture.test.ts` that enforces the frontend's import boundaries.
2. **Keep visited tabs mounted** with React 19's `<Activity>`, so the
   Portfolio, the Bake-off and the Book keep their state across tab switches.
3. **"I merge after review"** for this upgrade's guarded PRs, this ADR
   included (§Rollout).

It changes no URL, no response shape and no backend code: no file under
`src/tail_lab/` changes in any batch. It builds on `docs/adr/0017` and `0028`
(one control surface; the rail shows what the open tab reads), `0021` (desk
vocabulary), `0022` and `0023` (who may merge what), and `0037` (the routers
the `api/` modules mirror).

## Context

What already holds, at `bb42273` (origin/main, 2026-12-17):
- every `fetch(` call in `frontend/src` is in `src/api/client.ts`;
- TypeScript is `strict`, with `noUncheckedIndexedAccess` and
  `erasableSyntaxOnly` (`tsconfig.app.json`);
- the only runtime dependencies are `react` and `react-dom` (19.2.8);
- every tab but the opening one is a lazy chunk behind a `ChunkBoundary`;
- the Playwright suite is hermetic and gates the deploy (`docs/adr/0017`).

The wiring around them was never shared, so each panel re-does it:

- **One file holds the whole client.** `src/api/client.ts` is 1,637 lines:
  23 fetchers, each with its own copy of the ok-check, and 23
  `(await resp.json()) as T` casts. 40 files in `src/` and 13 in `e2e/`
  import it.
- **20 of the 23 fetchers drop the server's reason.** They throw
  `` `GET <path> failed: ${resp.status}` `` and never read FastAPI's
  `detail`. Only the hedge overlay keeps it (inline, string `detail` only,
  `client.ts:1389-1394`), and the book plan and model plan (through
  `detailOf`, `client.ts:1402`, which also joins a 422's list of messages).
  - For example, `NameSignals.tsx:161-164` renders "SPY is not in the signal
    test (GET /api/putlab/signal-test/spy failed: 404)". The server had
    said why: `'spy' is not in this signal test` (`putlab_routes.py:1241`).
  - Two components drop it a second time, even where the client kept it:
    `Portfolio.tsx:88` and `:122` print `… failed (<status>)` for any
    `ApiError`, and the Bake-off's `errorText` (`BakeOff.tsx:101-102`) prints
    `The <what> failed: <status>.`
- **Four ways to read.**
  - The shell's `useCachedResource` (`PutLab.tsx:179-227`) maps a 404 to
    `no-data` and a 422 to `error`.
  - `useRead.ts` maps both 404 and 422 to `missing` (used by `NameSignals`
    and `NameCoverage`).
  - Five components run their own fetch effect: `StrikeBuild.tsx:72`,
    `MarksChart.tsx:135`, and the Book's `OverlayView.tsx:62`,
    `BookPlan.tsx:40` and `ModelPlan.tsx:24`.
  - Four button-driven fetches pass no `AbortSignal`: `Portfolio.tsx:83` and
    `:98`, `BakeOff.tsx:119` and `:252`.

  The frontend declares ten status unions (`loading`, `ready`, `error`
  and variants), two of them the hooks' own (`ResourceState`, `Read`).
- **Caches of two kinds.** Ten module-level `Map`s in `PutLab.tsx:155-164`
  evict first-in-first-out at 50, under a comment that calls it "LRU-ish"
  (`:167`). `StrikeBuild`'s `PREVIEWS` clears itself whole at 24
  (`StrikeBuild.tsx:81`).
- **A stale read is re-checked by hand.** For one debounce after a name change
  the previous name's payload is still `ready`, so the shell compares names
  before showing it (`PutLab.tsx:513-518`).
- **The shell does everything.** `PutLab.tsx` is 689 lines. It holds the
  layout measurement, the sheet, the dateline, the prefetch, ten cached reads,
  the three market-wide reads and the chunk boundary. 13 files import types
  from it: `ResourceState` in nine, `TabId` in four.
- **Panels fetch, though `ARCHITECTURE.md` says they take data as props.**
  Besides the shell, nine files in `components/putlab/` call a fetcher.
- **Nothing runs a unit test.** There is no test runner besides Playwright.
  Pure modules such as `format.ts`, `chart.ts`, `rail.ts` and `rankOrder.ts`
  are tested only through the browser. `docs/STANDARDS.md` §e already expects
  "vitest once a frontend test suite exists".
- **CI does not lint the frontend.** `ci.yml`'s `e2e` job runs `typecheck`,
  `build` and `e2e`, but not `npm run lint`; only `make local-ci` runs oxlint.
  `react/exhaustive-deps` is not on in `.oxlintrc.json`, so the three
  `eslint-disable-next-line react-hooks/exhaustive-deps` comments
  (`useRead.ts:30`, `PutLab.tsx:223`, `BookPlan.tsx:62`) suppress a rule that
  never runs. With it and `typescript/no-explicit-any` turned on, oxlint 1.78
  reports 0 findings in `src/` and `e2e/`.
- **The response types' source is misdescribed.** `client.ts:1-2` says the
  types mirror `api/schemas.py`. Of the 23 fetchers' response models, 6 are
  defined there; 13 are in `research/`, 2 in `contracts/`
  (`OptionsCadence`), 1 in `api/coverage_routes.py` and 1 in `feedback/`.
  `docs/STANDARDS.md` §c names an end-state `frontend/src/types.ts` mirrored
  from `contracts/`. Nothing checks the hand-mirrored types against the
  server.
- **Backend tests read frontend files by path,** so moving a file can break
  them, or worse, leave one passing while it scans less:
  - `tests/test_frontend_explained_headers.py` scans
    `frontend/src/components/putlab/**/*.tsx` and names `Th.tsx`, `StatK.tsx`,
    `views/PitchView.tsx`, `Ledger.tsx` and `views/SurfaceView.tsx` relative to
    that root. A `.tsx` moved out of the root silently leaves the scan.
  - `tests/test_frontend_signal_wording_parity.py:16-18` reads
    `signalWording.ts`, `client.ts` and `preregistered.ts`.
  - `tests/test_api_putlab.py:525` and `:550` read `STRIP_BAKEOFF` and
    `STRIP_SIGNAL_TEST` out of `components/putlab/types.ts`.
  - `tests/test_research_backtest_index_leg.py:613` reads
    `views/planFormat.ts`.
  - (`tests/test_ingestion_kaggle_spy.py` scans all of `frontend/src`, and is
    unaffected.)

### Bugs

- **B1: a failed regime read shows "Loading" forever.** `PutLab.tsx:319-321`
  fetch the universe, the regimes and the VIX stretch once, with
  `.catch(() => {})` and no retry. `RegimeView.tsx:32-37` renders "Loading the
  regime timeline…" whenever `regimes` is null or has no segments, so one 5xx
  leaves the tab spinning. (A failed universe read is caught too, but the
  rail falls back to its built-in names, `ParamRail.tsx:74-78`.)
- **B2: the server's reason is dropped**, in the client and in two components
  (above).
- **B3: leaving a tab throws its state away.** The views render conditionally
  (`PutLab.tsx:636-667`), so a round trip resets:
  - the Portfolio's legs, window and result (`Portfolio.tsx:61-66`);
  - the Bake-off's top-K and both runs (`BakeOff.tsx:113-115`, `:248`);
  - every input on the Book (`OverlayView.tsx:52-58`), which also refetches
    the hedge overlay on each visit (`:62`, no cache).

  The shell already lifted the ranking's sort out of the Workspace for exactly
  this reason (`PutLab.tsx:276-279`).
- **B4: a formatter breaks the page's minus-sign rule.** `format.ts:10-11` and
  `:29-31` require a true minus (U+2212). `SmileSection.tsx:22` formats with
  bare `toFixed`, so `atm_skew` (`:95`, `:238`) and `butterfly_min_g` (`:56`,
  negative exactly when the butterfly check fails) print an ASCII hyphen.
  `e2e/smile.spec.ts:41` pins the hyphen: `'butterfly FAILS (min g -0.0329)'`.

## Decision

1. **`api/http.ts` is the one place that calls `fetch`.**
   - It exports `getJson<T>` and `postJson<T>`, the only cast from a response
     body to a type.
   - On a non-2xx response it throws `ApiError` with `status`, `detail` (the
     server's text, or `null`) and `message` (`detail`, else
     `<METHOD> <path> failed: <status>`). `detail` is read the way `detailOf`
     reads it today: a string as is, a 422's list joined as `field: msg`.
   - The fetchers move out of `client.ts` into `api/<router>.ts`, one module per
     ADR 0037 router (`screen`, `bake_off`, `tape`, `regime`, `surface`,
     `marks`, `book`, …), so one frontend module mirrors one backend router.
     There is also `api/feedback.ts` for the feedback write, and one module for
     the types more than one router returns (`DividendBasis`, `QuoteCoverage`,
     …). If ADR 0037's batch 5 moves an endpoint, the fetcher follows it.
   - **No compatibility re-export at the end.** `client.ts` goes away, and
     every importer moves, the e2e fixtures included. (Batch 1's temporary
     re-export of `ApiError` goes with it.)
   - A component that rewrites an `ApiError` into a status-only sentence
     (`Portfolio.tsx:88`, `:122`, `BakeOff.tsx:101-102`) shows `message`
     instead, in its surface's batch.

2. **One read hook, `useResource`, and one action hook, `useAction`.**
   - **`shared/resource.ts`, with no React.** `defineResource({ key, fetch,
     cap })` owns its cache: a real LRU (a hit moves the entry to the back),
     bounded by `cap`. It keeps successful responses only: an error or an
     absent result is never cached. It runs in node, so Vitest tests it with a
     fake `fetch`.
   - **`shared/useResource.ts`.** `useResource(resource, params | null,
     { debounceMs })`, where `null` disables the read as the shell's `null`
     keys do today.
     - It returns `loading`, `ready`, `absent` or `error`. The latest request
       wins, and every state carries the key it belongs to, so a consumer
       never re-checks a name by hand.
     - **No settled request leaves it `loading`:** B1's failure mode is a
       state the hook cannot reach, and a Vitest case pins it.
   - **What counts as absent.** A 404 is `absent`; any other failure is
     `error`. A resource may also declare 422 absent (`absentOn: [404, 422]`),
     which keeps today's wording for the reads that rely on it
     (`NameSignals`, `NameCoverage`, `MarksChart`). Both states carry the
     server's `message`.
   - **A failed read is retried when its key comes back.** Today a key goes
     `null` when its tab is hidden, and a fresh key retries a failed read
     (`e2e/ranking.spec.ts:1320`, "the signal-test line never follows the
     rail", relies on it). `useResource` keeps that.
   - **`useAction`** serves the button-driven runs (Portfolio, Bake-off). A new
     run aborts the previous one; nothing else aborts it. In particular hiding
     the tab must not abort it (Decision 4), or a Bake-off run started before a
     tab switch would come back empty.
   - `useCachedResource`, `useRead`, the ten shell `Map`s, `PREVIEWS` and the
     hand-written fetch effects all move onto these hooks, each in its own
     surface's batch.

3. **A folder per surface, and an enforced import graph.** The target layout:

   ```
   frontend/src/
   ├── api/        http.ts + one module per ADR 0037 router: fetchers and types, no React
   ├── shared/     useResource, useAction, format, chart, Th, StatK, ConceptInfo,
   │               the controls' type and constants (today components/putlab/types.ts)
   ├── shell/      the tab shell: layout, sheet, dateline, TabNav, ParamRail, rail,
   │               the market-wide reads, and the Workspace tab's composition
   ├── screen/  tape/  bake-off/  regime/  marks/  surface/  book/  pitch/
   ├── portfolio/  glossary/
   └── content/    unchanged
   ```

   - **Folder names.** The surface folders use ADR 0021 §3's closed list.
     "Workspace" is not on it and names no folder. The Workspace tab is the
     Screen's strip above the Tape, so `shell/` lays it out from `screen/`
     and `tape/`. The Portfolio and Glossary tabs have no desk word, so their
     folders keep their tab ids as code names, not as new surface words.
     Renaming those tabs is ADR 0021's queue, not this ADR's.
   - **The import graph,** enforced by `src/architecture.test.ts` under
     Vitest. It reads the source with node's `fs`, so it needs no DOM:
     1. `fetch(` appears only in `api/http.ts`.
     2. `api/` imports nothing outside `api/`.
     3. A surface folder imports `api/`, `shared/` and `content/`, and never
        another surface folder or `shell/`. Only `shell/` imports surface
        folders.
     4. `shared/` imports no surface folder and not `shell/`.
     5. A `.tsx` file imports only types from `api/`. Its reads go through a
        resource or action defined in a `.ts` file.
   - **Where today's crossings go.** `NameCoverage` (Workspace) draws with the
     Marks tab's `MarksChart`. A batch resolves a crossing either by moving the
     shared piece to `shared/` or by having `shell/` compose the two. It is
     never resolved by an exception in the test.
   - **Migration.** Until batch 3, `api/client.ts` is exempt from rule 1.
     Until the last batch, `components/` (today `putlab/` and
     `FeedbackPanel.tsx`) is the unmigrated remainder: the rules do not apply
     inside it, and a migrated
     folder may import from it only the shared leaves (`format`, `chart`, `Th`,
     …) that have not reached `shared/` yet, plus, for `shell/` alone, the
     views whose surface has not moved. The last batch deletes the directory,
     and with it this clause.
   - **Pure logic leaves `.tsx` when its file moves**, as `rankOrder.ts`,
     `rail.ts` and `signalWording.ts` already did. For example `sviVol`
     (`SmileSection.tsx:24`) and `regimeOn` (`StrikeBuild.tsx:44`) become
     plain `.ts` modules with Vitest cases. The local formatters go the same
     way: 9 `pct`s, 3 `pp`s, 3 `num`s and 2 `bp`s become `shared/format.ts`'s,
     each in the batch that moves its file.

4. **The shell keeps visited tabs mounted, with `<Activity>`** (Dio,
   2026-12-16). `react` 19.2.8 exports `Activity`.
   - The shell records which tabs have been opened. Each opened tab renders
     inside `<Activity mode={tab === id ? 'visible' : 'hidden'}>`, in its own
     `ChunkBoundary` and `Suspense`. An unopened tab renders nothing, so its
     chunk still loads only on first use.
   - **What hiding does.** React hides a hidden boundary's children with
     `display: none` and keeps their state. It **destroys their effects** and
     re-creates them when the tab is shown again. So:
     - a read inside a hidden tab is aborted, and runs again on return;
       through `useResource`, a read that had completed is a cache hit;
     - a read with no cache refetches on return, exactly as it does today on
       remount. The Book is the case worth fixing first: batch 1 puts its
       reads on `useResource` before batch 2 brings `<Activity>`, so its
       return does not refetch the hedge overlay;
     - a `useAction` run keeps going while hidden (Decision 2).
   - The shell's own reads stay gated by a `null` key off their tab, as today.
     `<Activity>` changes what a tab keeps, not what it reads, so ADR 0017 and
     ADR 0028 stand. `ParamRail` keeps its `key={tab}` remount.
   - The lifted `rankSort` (`PutLab.tsx:276-279`) stays where it is. It is
     correct either way, and moving it back would be churn.
   - Each tab has its own `role="tabpanel"` element with the id `TabNav`'s
     `aria-controls` already names (`panel-<id>`, `TabNav.tsx:93`).

5. **The types are checked against the server, not generated.**
   `docs/STANDARDS.md` §d chose hand-mirrored types, with a field-level drift
   check as the future addition. This ADR adds that check:
   - A committed extract of the OpenAPI schemas the frontend reads keeps
     names, types, nullability, enums and `required`, and drops descriptions,
     so a docstring edit does not churn it.
   - A pytest pins the extract to `app.openapi()`. It reads the app and
     changes nothing under `src/tail_lab/`.
   - A Vitest test compares the `api/` types with the extract through the
     TypeScript compiler API (`typescript` is already a devDependency). It
     fails on a field whose type, nullability or enum differs, and on a
     TypeScript field the server lacks. A server field the UI never declares
     is allowed.
   - Each CI job checks its own side against the one committed file, so
     neither job needs the other's runtime. The first run records whatever
     drift exists today: the batch fixes it or lists it in the PR.

6. **CI runs what the frontend can already prove.** `ci.yml`'s `e2e` job gains
   `npm test` (Vitest) and `npm run lint`, ahead of `build`. `.oxlintrc.json`
   turns on `react/exhaustive-deps` and `typescript/no-explicit-any`, which
   report 0 findings today, so the three existing `eslint-disable` comments
   start meaning something. `make local-ci` gains `npm test`.

### Left alone, on purpose

- **No runtime validation of responses** (no zod, no hand-written decoders).
  The drift check proves the types match the server's schema at build time,
  and a decoder for each interface would roughly double the client's size for
  no extra guarantee in a single-backend app.
- **No data-fetching or state library.** A dozen keyed reads and two button
  runs do not need TanStack Query, whose defaults (refetch on focus, stale
  time) would have to be switched off to match "bronze is immutable for an
  `as_of`". It would also be the third runtime dependency.
- **No router.** Putting the tab and controls in the URL is a product
  decision, not wiring.
- **No component tests in a DOM.** Vitest runs in node only. Rendered
  behaviour stays the hermetic e2e suite's job (`ARCHITECTURE.md`: "assert on
  rendered behaviour").
- **One stylesheet, one control surface, lazy chunks, the hermetic e2e
  suite.** `putlab.css`, `ParamRail` (ADR 0017, 0028) and the
  `ChunkBoundary` stay as they are.
- **The prefetch** (`PutLab.tsx:469-496`) moves with the shell, unchanged. At
  the default controls it warms 6 combos, each a backtest and a verdict read.
  Changing it needs a measurement first.
- **Accessibility fixes** are not decided here. A batch may fold one in for a
  file it moves, and says so in its PR.

### Point-in-time rules every batch keeps

- **The client never sends or computes an `as_of`.** No fetcher sends one
  today: the server resolves each read's date itself, in UTC
  (`docs/adr/0037`, Decision 1). Every date the page shows comes from the
  response that carries it (`as_of`, `snapshot_ids`). No batch adds a
  client-side date to a request or to a cache key.
- **Caches live in memory, for one page session.** The only thing persisted
  today is the sheet (`localStorage`, `PutLab.tsx:263-295`). No batch
  persists a response (`localStorage`, `sessionStorage`, IndexedDB): a persisted
  read would show the previous day's answer as today's after the 21:30 UTC
  sweep. A page left open across the sweep still shows its earlier reads
  until reload. That is today's behaviour, and this ADR does not change it.
- **A key holds exactly its read's real dependencies.** This is
  `ARCHITECTURE.md`'s existing rule. Moving a read onto `useResource` keeps
  its key's fields verbatim.
- **A read is shown only for the key it was made for.** `useResource` carries
  the key with its data, so the shell's hand-written name check
  (`PutLab.tsx:513-518`) becomes the hook's guarantee, with a Vitest case.

### Rollout

Each batch is one PR, built locally and pushed once. **Every batch is
adversarially reviewed before it is pushed** (Dio, 2026-12-16). Review cannot
wait for the PR: a batch that touches no guarded path auto-merges and deploys
as soon as CI is green (ADR 0016, 0025).

**A batch that touches a guarded path is merged by the session, after that
review.** This is a stated exception to `docs/adr/0022` and to `CLAUDE.md`'s
rule that guarded-path changes "need a human-merged PR". Dio granted it on
2026-12-16, choosing "I merge after review" for this upgrade's guarded PRs. It
covers ADR 0038's batches only; ADR 0022 is otherwise unchanged.

**None is work for the weekly cleanup agent.** Its rule is that `tests/` pass
unchanged (ADR 0023), and batches 1, 2, 3, 5, 7 and 11 change a backend test
that reads a frontend path. The others are steps of this sequence, not
cleanup.

**Guarded paths.** A path is guarded when it matches `automerge.yml`'s
`^docs/adr/|^\.github/|^\.claude/|^ARCHITECTURE\.md$|^docs/STANDARDS\.md$|^README\.md$|^docs/AGENT_MISSION\.md$|^docs/END_STATE\.md$|^pyproject\.toml$`.
**Guarded batches: 0, 1, 2, 3 and 12.**

**Open agent PRs that touch `frontend/`** (2026-12-17):
- **#212** (draft, mergeable): `client.ts`, `RankingStrip.tsx`,
  `StrikeBuild.tsx`, `format.ts`, `e2e/fixtures/putlab.ts`,
  `e2e/ranking.spec.ts` and `e2e/strike-rule.spec.ts`.
- **#214** (not a draft): `client.ts`, `BakeOff.tsx`,
  `e2e/fixtures/putlab.ts` and `e2e/bakeoff.spec.ts`. It conflicts with
  `main` today and its last CI run failed at "Install Chromium"
  (2026-11-11), so it is not auto-merging.

A batch that edits a file one of them edits waits for that PR to land or
close. **Before opening each batch, re-run `gh pr list` for new agent PRs
touching the same files.** `e2e/fixtures/putlab.ts` is shared, and is the
likeliest conflict.

**Every e2e assertion a batch changes is listed in its PR,** with the
behaviour change that requires it. An assertion changed for any other reason
is a weakened test.

0. **This ADR,** with the matching `ARCHITECTURE.md` and `CLAUDE.md`
   corrections. Guarded (`docs/adr/`, `ARCHITECTURE.md`).
1. **Pilot: the Book, with the tooling.** No open PR touches the Book. It owns
   three of the five hand-written fetch effects and all three fetchers that
   keep `detail`.
   - **Tooling:**
     - Vitest (`vitest` 5.x accepts `vite` 8 as a peer), `npm test`;
     - `src/architecture.test.ts`;
     - Decision 6's CI steps and lint rules.
   - **`api/http.ts`, and `api/book.ts`** with the hedge-overlay, book-plan
     and model-plan fetchers and their types, cut from `client.ts:1255-1559`.
     The rest of `client.ts` waits for batch 3, so this batch edits no line
     #212 or #214 edits. `ApiError` moves into `http.ts` too. Until batch 3,
     `client.ts` imports and re-exports it, so there is one class and every
     existing `instanceof ApiError` still holds.
   - **The hooks:** `shared/resource.ts`, `shared/useResource.ts` and
     `shared/useAction.ts`, with node tests.
   - **The Book moves to `book/`** (`OverlayView`, `BookPlan`, `BookPlanBar`,
     `LumpBook`, `HoldSize`, `ModelPlan`, `PlanVerdict`, `planFormat`), and
     its three fetch effects move onto `useResource`.
   - **B4:** `SmileSection`'s `num` uses `fmtFixed`, with a Vitest case for
     the minus. `e2e/smile.spec.ts:41` changes to `−0.0329`.
   - **Tests that change:**
     - `tests/test_frontend_explained_headers.py` widens its root from
       `components/putlab` to `frontend/src`, because this batch is the
       first to move a `.tsx` out of the old tree. Its named paths follow, and
       a bare `<th>` planted in a moved file must turn it red;
     - `tests/test_research_backtest_index_leg.py:613` (`planFormat.ts`'s
       path);
     - the type imports in `e2e/book.spec.ts`, `e2e/book-plan.spec.ts`,
       `e2e/hold.spec.ts` and `e2e/fixtures/{hedge-overlay,book-plan,model-plan}.ts`.
   - Guarded: `.github/workflows/ci.yml`, and `ARCHITECTURE.md`'s frontend
     section.
2. **The shell, `<Activity>` and B1.**
   - `PutLab.tsx` becomes `shell/`: layout measurement, sheet, a pure dateline
     function with Vitest cases, the market-wide reads and the tab host.
   - The market-wide reads move onto `useResource`. A failed regimes read
     shows an error on the Regime tab, and an empty history says so, instead
     of "Loading" (B1). The universe keeps the rail's built-in fallback.
   - `<Activity>` lands (Decision 4), fixing B3. `TabId` moves to `shell/`.
   - `useCachedResource` and the ten cached reads move into `shell/` verbatim.
     Each read moves onto `useResource` in its surface's batch, and the hook is
     deleted with its last read.
   - **This batch edits no file an open PR edits.** `RankingStrip.tsx` (#212)
     and `BakeOff.tsx` (#214) import `ResourceState` from `./PutLab`, so
     `components/putlab/PutLab.tsx` shrinks to a re-export of that one type.
     It goes in batch 3.
   - `FeedbackPanel.tsx`, the footer's feedback form, moves to `shell/`, its
     submit onto `useAction`.
   - The shared leaves that no file in an open PR imports move to `shared/`:
     `StatK`, `chart`, `ChartLabels`, `preregistered`, `provenance` and
     `regimeColors`. `Th`, `ConceptInfo`, `signalWording`, `StandaloneNote`,
     `types.ts` and `format.ts` are imported by `RankingStrip.tsx`,
     `StrikeBuild.tsx` or `BakeOff.tsx`, so they wait for batch 3.
   - **Tests that change:**
     - `tests/test_frontend_signal_wording_parity.py:18` (`preregistered.ts`'s
       path);
     - `test_frontend_explained_headers.py`'s `WRAPPERS` (`StatK.tsx`).
   - **New e2e, in a new spec file:** the Portfolio's, the Bake-off's and the
     Book's state survive a round trip, and the Regime tab reports a failed
     read. (`e2e/bakeoff.spec.ts` is #214's file.)
   - **Specs that visit more than one tab** must pass. CSS, text and test-id
     locators also match elements under a hidden `<Activity>`, because they
     are `display: none`, not removed, and the opening tab stays in the page
     once the reader leaves it. Those specs: `chrome`, `rail`, `ranking`,
     `pitch`, `hold`, `health`, `explained`, `strike-rule`, `book-plan` and
     `smoke-live`.
   - Guarded: `ARCHITECTURE.md`.
3. **The `api/` split, B2 everywhere, and the drift check.** Waits for #212
   and #214 to land or close.
   - Every remaining fetcher moves onto `http.ts` in its router's module, and
     `client.ts` is deleted.
   - The shared leaves batch 2 left behind (`Th`, `ConceptInfo`,
     `signalWording`, `StandaloneNote`, `types.ts`, `format.ts`) move to
     `shared/`, and the `PutLab.tsx` re-export goes.
   - Decision 5's extract, pytest and Vitest drift test.
   - **Assertions that pin the status-only text** move to the served
     `detail` (the mock answers `{"detail":"boom"}`):
     - `e2e/ranking.spec.ts:951`, `:1310`;
     - `e2e/sweep.spec.ts:97`;
     - `e2e/workspace.spec.ts:75`.
   - **Paths that follow:**
     - every e2e importer of `client.ts`, and the comment at
       `e2e/fixtures/putlab.ts:2`;
     - `e2e/pitch.spec.ts:3` and `e2e/ranking.spec.ts:6` (`format.ts`);
     - `tests/test_frontend_signal_wording_parity.py:16`, `:17`;
     - `tests/test_api_putlab.py:525`, `:550` (`types.ts`);
     - `test_frontend_explained_headers.py`'s `WRAPPERS` (`Th.tsx`);
     - the comment at `e2e/ranking.spec.ts:484` ("A tab round trip unmounts
       the Workspace"), false since batch 2; its test stays.
   - It may be two PRs, the shared moves first, if one is too large to
     review.
   - `docs/STANDARDS.md` §c and §d name `api/` in place of `types.ts` and
     describe the drift check as built. The pytest needs no CI change: CI's
     `backend` job already runs everything under `tests/`.
   - Guarded: `docs/STANDARDS.md`, `ARCHITECTURE.md`.

**Batches 4 to 11 are one PR per surface.** Each moves its files to its
folder, its reads onto `useResource` or `useAction`, its local formatters onto
`shared/format.ts`, and its pure logic into `.ts` with Vitest cases. They
follow batch 2, which creates `shared/` and `shell/`. None touches a guarded
path: batch 1 words `ARCHITECTURE.md` to stay true as they land. Batches 4 to 8
touch no file in an open agent PR, so their order is free, and they may land
before or after batch 3:

4. **`marks/`:** `MarksView`, `MarksChart`.
5. **`surface/`:** `SurfaceView`, `SmileSection`, and the Surface and Smile
   reads. `test_frontend_explained_headers.py` names `views/SurfaceView.tsx`.
6. **`regime/`:** `RegimeView`.
7. **`pitch/`, with `glossary/`:** neither tab makes a read, so the Glossary
   rides along rather than costing a PR of its own.
   `test_frontend_explained_headers.py` names `views/PitchView.tsx`.
8. **`portfolio/`:** `Portfolio`, `PortfolioView`, `EquityCurve`, onto
   `useAction`. `Portfolio.tsx:88` and `:122` show the server's `message`.

The last three wait for open PRs:

9. **`bake-off/`,** after #214: `BakeOff`, `BakeOffView`, `SignalTest`,
   `BeyondVol`, onto `useAction`. `errorText` shows `message`, so
   `e2e/bakeoff.spec.ts:543` and `:761` change.
10. **`screen/`,** after #212: `RankingStrip`, `BestReturnTable`, `rankOrder`
    and `rankShade`.
11. **`tape/`,** after #212: the rest of the Workspace's panels (including
    `MemoryTeaser`), `StrikeBuild`'s `PREVIEWS` onto a resource, and
    `NameSignals` and `NameCoverage` off `useRead`. `useRead.ts` is deleted,
    and the `NameCoverage`/`MarksChart` crossing is resolved (Decision 3).
    `test_frontend_explained_headers.py` names `Ledger.tsx`.

And then:

12. **Last:** `components/` is gone, so `architecture.test.ts` drops its
    migration clause. `ARCHITECTURE.md`'s frontend section is rewritten to the
    end state. Guarded: `ARCHITECTURE.md`.

**While these batches land, no new read, cache or status union is added the
old way.** Until batch 1 lands, a new read follows `ARCHITECTURE.md`'s "New
Put Lab panel" row. From batch 1 on, it is a resource on `useResource`, or an
action on `useAction`, in its surface's folder if that folder exists.

## Consequences

- **The page says why.** From batch 3, every failure shows the server's own
  reason, which the server already writes for exactly that purpose.
- **A failed read is a state the page shows,** never a spinner (B1). A
  migrated surface cannot regress into one, because the hook has no such
  state.
- **The reader keeps their place.** A built Portfolio, a Bake-off run and a
  Book plan survive a look at another tab (B3), at the cost of keeping each
  visited tab's DOM in the page.
- **The boundaries are tested, not remembered.** `architecture.test.ts`
  enforces the import graph, the drift test the types, and CI starts running
  oxlint.
- **The cost is review time and test churn.** Thirteen PRs (batches 0 to 12;
  the Glossary rides with the Pitch). Six change a backend test that reads a
  frontend path, so none can be the cleanup agent's. Each is
  adversarially reviewed before its push. That review is the only reader the
  surface batches get, because they auto-merge on green. Batches 0, 1, 2, 3
  and 12 are guarded and are merged by the session after review.

### Rejected

- **Lifting every tab's state into the shell**, as `rankSort` was. The shell
  would own the Portfolio's legs, the Bake-off's runs and the Book's inputs,
  the opposite of splitting it. `<Activity>` keeps each tab's state where it
  is declared.
- **Generating the types (`openapi-typescript`).** It is a new dependency, it
  reverses STANDARDS §d's hand-mirroring choice, and the drift check gives
  the same guarantee for the fields the UI declares.
- **`node --test` instead of Vitest.** It runs `format.ts` and `chart.ts`
  today. It cannot resolve an import without its `.ts` extension, though
  (`rail.ts` imports `./types`), so every tested module's imports would
  change. Vitest reuses the Vite config already here.
