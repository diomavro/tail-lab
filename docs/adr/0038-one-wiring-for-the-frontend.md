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
  negative exactly when the butterfly check fails) print an ASCII hyphen, as
  does `risk_reversal_25` (`:239`, its own `toFixed`). `e2e/smile.spec.ts:41`
  and `:43` pin the hyphens: `'butterfly FAILS (min g -0.0329)'` and
  `'-4.1 pts'`.

## Decision

1. **`api/http.ts` is the one place that calls `fetch`.**
   - It exports `getJson<T>` and `postJson<T>`, the only cast from a response
     body to a type.
   - On a non-2xx response it throws `ApiError` with `status`, `detail` (the
     server's text, or `null`) and `message` (`detail`, else
     `<METHOD> <path> failed: <status>`). `detail` is read the way `detailOf`
     reads it today: a string as is, a 422's list joined as `field: msg`.
   - Its constructor stays `new ApiError(message, status)`, with `detail` an
     optional third argument, so the 23 existing `new ApiError(…)` calls in
     `src/` keep compiling unchanged.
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
     absent result is never cached. It also has `warm(params, signal)`,
     which fetches and caches a key without a component, for the shell's
     prefetch (`prefetchCombo`, `PutLab.tsx:252`, `:257`). Like the prefetch
     today (`if (!BACKTEST_CACHE.has(key))`, `PutLab.tsx:251`), `warm` skips
     a key already cached and sends nothing. `warm` fills the cache only on
     success. A reader whose key `warm` is still fetching sends its own
     request, as today; joining `warm`'s request is left out on purpose,
     because the prefetch aborts its requests on the next control change
     and so could not own a reader's request.
   - **The read state machine lives in the same module, with no React.** A
     resource holds a shared cache and an in-flight table, keyed by its key.
     Each consumer reads through its own **read handle**, created lazily by
     the adapter and free of side effects until subscribed. The handle owns
     what is per-consumer: debounce, latest-wins, settling, and the
     consumer's current state, which is what lets it keep that state (a
     `ready` one marked `stale`) while a new key is pending (a store per key could not: it has no
     memory of the previous key). Clock and `fetch` are injected, so Vitest
     tests handles and resources in node. B1's "no settled request leaves it
     `loading`" and "a state carries the key it was made for" are pinned on
     the handle.
     - **Aborts are reference-counted** per in-flight key. A request is
       aborted only when its last subscriber leaves or moves on, so a key
       shared by several readers is never aborted under one of them.
       `SIGNAL_STRIP_CACHE` is such a shared key (`PutLab.tsx:449-450`),
       though its two readers are tab-exclusive today (`:372-373`), so they
       do not overlap.
     - **A fetch starts only from `subscribe`,** and always through the
       injected clock, even with no debounce. A StrictMode
       subscribe-unsubscribe-subscribe then sends one request, not two.
     - **`snapshot(key)` is pure**, and the same rule holds for the
       subscribed key during its debounce. If the key has a cached entry, it
       returns that entry as `ready` (as `useCachedResource` does,
       `PutLab.tsx:186-198`). Otherwise it returns the handle's current
       state, with a `ready` state marked `stale`; and if the handle has never
       held a state, `{ status: 'loading', key }`. This is today's behaviour:
       `useCachedResource` keeps its current state through the debounce
       (`:199-203`), whatever that state is. A snapshot read never reorders
       the LRU; only a fetch's success or a subscription's cache hit does.
     - **Keys are strings.** An object key would be a new value every render
       and re-subscribe each time.
     - **A `null` key neither subscribes nor fetches,** and its snapshot is
       the handle's current state, as a `null` key leaves the state alone
       today.
     - **Snapshots are cached** per key, handle state and cache entry: a
       handle returns the same object until one of those changes, as
       `useSyncExternalStore` requires.
   - **`shared/useResource.ts`.** `useResource(resource, params | null,
     { debounceMs })`, where `null` disables the read as the shell's `null`
     keys do today. It is a thin adapter: it keeps one read handle per
     component (lazily, in a ref) and holds no logic of its own. **It binds
     both functions to the key,** because React re-subscribes
     `useSyncExternalStore` only when `subscribe` itself changes:
     `subscribe = useCallback(cb => handle.subscribe(key, cb), [handle, key])`
     and `getSnapshot = () => handle.snapshot(key)`. A key change therefore
     unsubscribes the old key (its refcount drops, and it is aborted if that
     was the last subscriber) and subscribes the new one, which starts its
     debounce. A handle with one stable `subscribe` would never fetch a new
     key.
     `useAction` is the same over an action handle, which never aborts on
     unsubscribe (below). Node cannot run effects, so the adapters are covered
     by e2e, not Vitest:
     - batch 1: `e2e/book-plan.spec.ts:338` (typing is debounced into one
       request), with `e2e/book.spec.ts` for the Book's other reads;
     - batch 5: `e2e/rail.spec.ts:378-396` (no stale read is shown under the
       new name);
     - batch 11: `e2e/health.spec.ts:105-114` (a `null` key sends no read)
       and `e2e/ranking.spec.ts:1320` (retry when a key returns).
     - It returns `loading`, `ready`, `absent` or `error`. The latest request
       wins, and every state carries the key it belongs to, so a consumer
       never re-checks a name by hand.
     - **During a key change it does what `useCachedResource` does today**
       (`PutLab.tsx:199-203`): whatever state the handle holds stays for the
       debounce, still carrying its own key, and a `ready` one is marked
       `stale: true`; then the state is `loading` until the new request
       settles. The comment at
       `health.spec.ts:111-114` describes that sequence, and
       `rail.spec.ts:378-396` pins that the old value is never shown as the
       new key's. A no-flash variant (stale data until the
       new data lands) would be a visible change, and is not part of this ADR.
     - **No settled request leaves it `loading`:** B1's failure mode is a
       state the handle cannot reach, and a Vitest case on the handle pins
       it.
   - **What counts as absent.** A 404 is `absent`; any other failure is
     `error`. A resource may also declare 422 absent (`absentOn: [404, 422]`),
     which keeps `useRead`'s mapping for `NameSignals` and `NameCoverage`.
     Both states carry the HTTP `status` and the server's `message`, so a
     component that words each status itself keeps its wording:
     `MarksChart.tsx:145-152` writes one sentence for a 404 and another for a
     422, both as an error (`e2e/marks.spec.ts:55` pins the 404 one, under
     `role="alert"`), and its batch keeps both.
   - **A failed read is retried when its key comes back.** Today a key goes
     `null` when its tab is hidden, and a fresh key retries a failed read
     (`e2e/ranking.spec.ts:1320`, "the signal-test line never follows the
     rail", relies on it). `useResource` keeps that.
   - **`useAction`** serves the button-driven runs (Portfolio, Bake-off). A new
     run aborts the previous one; nothing else aborts it. In particular hiding
     the tab must not abort it (Decision 4), or a Bake-off run started before a
     tab switch would come back empty.
   - `useCachedResource`, `useRead`, the ten shell `Map`s, `PREVIEWS` and the
     hand-written fetch effects all move onto these hooks, in the batches
     §Rollout names.
   - **`ResourceState`, the state type the shell passes to views as props,
     moves to `shared/` in batch 2,** so a moved surface (Regime, Surface,
     Bake-off) can import it without importing `shell/`. Two shell reads feed
     two tabs each: `ACCURACY_CACHE` (the Workspace's accuracy panel and the
     Regime tab) and `SIGNAL_STRIP_CACHE` (the Workspace strip and the
     Bake-off headline). They stay on `useCachedResource` until batch 11, when
     the last Workspace consumer has moved; batch 11 moves them and every
     other remaining shell read onto `useResource`, and deletes both
     `useCachedResource` and `ResourceState`.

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
     1. A call to the global `fetch` (the pattern `(?<![\w.])fetch\(`)
        appears only in `api/http.ts`. It scans `src/**` except `*.test.ts`,
        whose fakes may name `fetch`. The lookbehind lets a property or
        parameter named `fetch`, such as `defineResource({ fetch })` or
        `x.fetch(…)`, through. A method written in shorthand (`fetch(signal)
        { … }`) would still match, so resources write `fetch: (signal) => …`.
     2. `api/` imports nothing outside `api/`.
     3. A surface folder imports `api/`, `shared/` and `content/`, and never
        another surface folder or `shell/`. Only `shell/` imports surface
        folders.
     4. `shared/` imports no surface folder and not `shell/`.
     5. A `.tsx` file imports only types from `api/`. Its reads go through a
        resource or action defined in a `.ts` file.
   - **Its own tsconfig.** `tsconfig.app.json` sets `"types": ["vite/client"]`
     and includes all of `src`, so a test file that imports `node:fs` would
     not typecheck there. Batch 1 excludes `src/**/*.test.ts` from
     `tsconfig.app.json` and adds a `tsconfig.test.json` (types `node` and
     `vitest`) to the references in `tsconfig.json`, beside the existing
     `tsconfig.node.json` and `tsconfig.e2e.json`.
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
     plain `.ts` modules with Vitest cases.
   - **The local formatters fold only where the text cannot change.** There
     are 9 `pct`s, 3 `pp`s, 3 `num`s and 2 `bp`s. Only two groups have
     identical bodies: the `pct` in `OverlayView.tsx:49`, `LumpBook.tsx:22`
     and `planFormat.ts:7`, and the `num` in `RankingStrip.tsx:67` and
     `PitchView.tsx:49`. The rest differ in scale (×100 or not), sign (`+`
     or none), minus (U+2212 or ASCII), suffix (`pp` or `pp/yr`, `bp/yr`),
     precision or null handling, and the e2e suite pins their output. An
     identical group becomes one function in `shared/format.ts`; every other
     variant stays as it is, or moves there under a name of its own. A change
     to any rendered figure is a behaviour change, named in its PR with the
     assertions it moves. The folding is batch 12's, after `format.ts` has
     reached `shared/` (batch 3); until then a moved file keeps its local
     formatters.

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
   - Each tab has its own `role="tabpanel"` element, inside its `<Activity>`
     boundary, with the id `TabNav`'s `aria-controls` already names
     (`panel-<id>`, `TabNav.tsx:93`). A hidden panel is `display: none`, so
     `getByRole('tabpanel')`, which skips hidden elements, finds only the open
     one. The e2e rule follows from that (batch 2).

5. **CI runs what the frontend can already prove.** `ci.yml`'s `e2e` job gains
   `npm test` (Vitest) and `npm run lint`, ahead of `build`. `.oxlintrc.json`
   turns on `react/exhaustive-deps` and `typescript/no-explicit-any`, which
   report 0 findings today, so the three existing `eslint-disable` comments
   start meaning something. `make local-ci` gains `npm test`.

### Left alone, on purpose

- **No runtime validation of responses** (no zod, no hand-written decoders).
  A decoder for each interface would roughly double the client's size, in an
  app with one backend.
- **No data-fetching or state library.** A dozen keyed reads and two button
  runs do not need TanStack Query, whose defaults (refetch on focus, stale
  time) would have to be switched off to match "bronze is immutable for an
  `as_of`". It would also be the third runtime dependency.
- **No router.** Putting the tab and controls in the URL is a product
  decision, not wiring.
- **No component tests in a DOM.** Vitest runs in node only, which is why
  the hooks' logic sits in resources and handles (Decision 2). Rendered behaviour, the
  hooks' adapters included, stays the hermetic e2e suite's job (`ARCHITECTURE.md`: "assert on
  rendered behaviour").
- **One stylesheet, one control surface, lazy chunks, the hermetic e2e
  suite.** `putlab.css`, `ParamRail` (ADR 0017, 0028) and the
  `ChunkBoundary` stay as they are.
- **What the prefetch warms** (`PutLab.tsx:469-496`) is unchanged: at the
  default controls, 6 combos, each a backtest and a verdict read. It moves
  as it is, still filling `BACKTEST_CACHE` and `REGIME_VERDICT_CACHE`, into
  the shell's `.ts` module in batch 2, and onto `warm` in batch 11, together
  with the two reads it warms. Changing what it warms needs a measurement
  first.
- **Not now: a drift check of the types against the server's OpenAPI.**
  STANDARDS §d names it as a future addition, but two things it needs are
  unspecified: how a TypeScript interface maps to its schema name, and what
  today's drift list is (the audit's was not kept). It needs its own
  decision.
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
  persists a response (`localStorage`, `sessionStorage`, IndexedDB). A
  persisted read would show an earlier day's answer as today's once the
  server's UTC date moves on, or once a new bronze partition lands (the
  weekday chain sweep is scheduled for 21:30 UTC, with a 05:00 UTC catch-up,
  `daily-chain-snapshot.yml:26`, `:40`). A page left open across either still
  shows its earlier cached reads until reload, as the shell's cached reads do
  today.
- **Some reads go from per-visit to per-session.** Today the Book's hedge
  overlay (`OverlayView.tsx:62`) and `MarksChart` (`MarksChart.tsx:135`) refetch every time
  their tab mounts. Once on `useResource` (batches 1 and 4), and with
  `<Activity>` keeping the tab (batch 2), a return to the tab is a cache hit,
  so a page left open across the sweep shows the earlier answer there too,
  until reload. Nothing is mislabelled: the date shown still comes from the
  response that carries it.
- **A key holds exactly its read's real dependencies.** This is
  `ARCHITECTURE.md`'s existing rule. Moving a read onto `useResource` keeps
  its key's fields verbatim.
- **A read is shown only for the key it was made for.** `useResource` carries
  the key with its data, so the shell's hand-written name check
  (`PutLab.tsx:513-518`) becomes the handle's guarantee, with a Vitest case.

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
unchanged (ADR 0023), and batches 1, 2, 3, 5, 7, 9 and 11 change a backend
test that reads a frontend path. The others are steps of this sequence, not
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

**`CLAUDE.md` changes with the code.** Its "partly aspirational" bullet for
`frontend/src/` says which folders exist; every batch that creates or empties
one updates that bullet in the same PR, as ADR 0037's batches do for `api/`.
(`CLAUDE.md` is not on the guarded list above.)

0. **This ADR,** with the matching `ARCHITECTURE.md` and `CLAUDE.md`
   corrections. Guarded (`docs/adr/`, `ARCHITECTURE.md`).
1. **Pilot: the Book, with the tooling.** No open PR touches the Book. It owns
   three of the five hand-written fetch effects and all three fetchers that
   keep `detail`.
   - **Tooling:**
     - Vitest (`vitest` 5.x accepts `vite` 8 as a peer), `npm test`;
     - `src/architecture.test.ts`;
     - Decision 5's CI steps and lint rules;
     - `tsconfig.test.json`, and `src/**/*.test.ts` excluded from
       `tsconfig.app.json` (Decision 3).
   - **`api/http.ts`, and `api/book.ts`** with the hedge-overlay, book-plan
     and model-plan fetchers and their types, cut from `client.ts:1255-1559`.
     The rest of `client.ts` waits for batch 3, so this batch edits no line
     #212 or #214 edits. `ApiError` moves into `http.ts` too. Until batch 3,
     `client.ts` imports and re-exports it, so there is one class and every
     existing `instanceof ApiError` still holds. The cut region defines every
     type it uses (`BookDividendBasis` is its own, `client.ts:1296`), so
     `api/book.ts` imports no type from `client.ts`.
   - **The hooks:** `shared/resource.ts` (resources and handles), with
     node tests, and the adapters `shared/useResource.ts` and
     `shared/useAction.ts`. This batch creates `shared/`.
   - **The Book moves to `book/`** (`OverlayView`, `BookPlan`, `BookPlanBar`,
     `LumpBook`, `HoldSize`, `ModelPlan`, `PlanVerdict`, `planFormat`), and
     its three fetch effects move onto `useResource`.
   - **Tests that change:**
     - `tests/test_frontend_explained_headers.py` widens its root from
       `components/putlab` to `frontend/src`, because this batch is the
       first to move a `.tsx` out of the old tree. Its named paths follow
       (`WRAPPERS`, the three names at `:91`, the `Th.tsx`/`StatK.tsx` reads
       at `:100-101`, the `BakeOff.tsx` reads at `:131-139`), and a bare
       `<th>` planted in a moved file must turn it red;
     - `tests/test_research_backtest_index_leg.py:613` (`planFormat.ts`'s
       path);
     - the type imports in `e2e/book.spec.ts`, `e2e/book-plan.spec.ts`,
       `e2e/hold.spec.ts` and `e2e/fixtures/{hedge-overlay,book-plan,model-plan}.ts`.
   - Guarded: `.github/workflows/ci.yml`, and `ARCHITECTURE.md`'s frontend
     section. Dependabot #229 and #232 also edit `ci.yml` (action bumps); the
     batch rebases over whichever has landed.
2. **The shell, `<Activity>` and B1.**
   - `PutLab.tsx` becomes `shell/`: layout measurement, sheet, a pure dateline
     function with Vitest cases, the market-wide reads and the tab host.
     `TabNav.tsx`, `tabs.ts`, `rail.ts`, `ParamRail.tsx` and `putlab.css`
     move with it. `WorkspaceView` stays in `components/putlab/views/` until
     batch 11 (it imports `RankingStrip`, #212's file); the shell imports it
     under the migration clause.
   - The market-wide reads move onto `useResource`. A failed regimes read
     shows an error on the Regime tab, and an empty history says so, instead
     of "Loading" (B1). The universe keeps the rail's built-in fallback.
   - `<Activity>` lands (Decision 4), fixing B3. `TabId` moves to `shell/`.
   - `useCachedResource` and the ten cached reads move into `shell/`. **This
     part is not verbatim.** `PutLab.tsx:4-17` imports thirteen fetchers and
     `ApiError` and calls them at `:392-463` and in `prefetchCombo`
     (`:252`, `:257`), which rule 5 forbids in a `.tsx`. So the fetcher calls,
     the caches and the prefetch move into a `shell/*.ts` module, and the
     shell's `.tsx` reads through it. The keys, the read logic and the
     prefetch's `Map`s stay as they are.
     `ResourceState` moves to `shared/` (Decision 2). The Surface and Smile
     reads move onto `useResource` in batch 5; all the others, the two shared
     ones included, in batch 11.
   - **This batch edits no file an open PR edits.** `RankingStrip.tsx` (#212)
     and `BakeOff.tsx` (#214) import `ResourceState` from `./PutLab`, so
     `components/putlab/PutLab.tsx` shrinks to a re-export of that type from
     `shared/`. The re-export goes in batch 3.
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
     - `test_frontend_explained_headers.py`'s `WRAPPERS` and
       `test_the_wrappers_carry_the_concept_button` (`StatK.tsx`).
   - **New e2e, in a new spec file:** the Portfolio's, the Bake-off's and the
     Book's state survive a round trip, and the Regime tab reports a failed
     read. (`e2e/bakeoff.spec.ts` is #214's file.)
   - **Every spec that clicks a tab now has two tabs mounted,** because the
     opening Workspace stays in the page, hidden, once another tab is clicked. CSS,
     text and test-id locators still match elements under a hidden
     `<Activity>`: they are `display: none`, not removed. That is 21 of the 27
     specs: `accounting`, `bakeoff`, `book-plan`, `book`, `chrome`,
     `explained`, `glossary`, `health`, `hold`, `marks`, `pitch`,
     `portfolio`, `price-build`, `rail`, `ranking`, `regime`, `shell`,
     `smile`, `smoke-live`, `strike-rule` and `surface`.
     - **The rule: a locator for tab content goes through the open tab's
       panel,** a shared e2e helper over `page.getByRole('tabpanel')`, never
       through `page` directly. Chrome outside the panels (masthead,
       dateline, tab list, rail, footer) and **portaled popovers** are still
       found on `page`: `ConceptInfo.tsx:178-205` portals its tooltip and
       dialog to `document.body`, which `e2e/explained.spec.ts:40`, `:63`,
       `:71`, `:77` and `:92` query.
     - **It is not retroactive.** The batch rescopes an assertion where it
       breaks; new assertions follow the rule.
     - **Known breaks:** `data-testid="accounting"` is on the Workspace's
       `StandaloneNote` (`StandaloneNote.tsx:6`, rendered at
       `WorkspaceView.tsx:86`), the Portfolio's and the Bake-off's, and on the
       Book's `OverlayView.tsx:94`, `BookPlan.tsx:74` and `ModelPlan.tsx:46`.
       So `e2e/accounting.spec.ts:15-16` (`toHaveCount(1)` after clicking
       Portfolio or Bake-off), `:28-32` and `e2e/book.spec.ts:84` match the
       hidden Workspace's note too. Each is scoped through the panel.
       `.pl-main` is today the single `role="tabpanel"`
       (`PutLab.tsx:635`); with one panel per tab, the bounding box read at
       `e2e/rail.spec.ts:67`, after a tab click, matches several and takes
       the open panel instead. (`e2e/health.spec.ts:61` reads one too, but
       clicks no tab first, so only one panel exists.)
     - The batch runs the whole suite and lists every other assertion the
       rule rescopes. **If one is in `bakeoff.spec.ts`, `ranking.spec.ts` or
       `strike-rule.spec.ts` (#212's and #214's files), the batch waits for
       that PR.**
   - Guarded: `ARCHITECTURE.md` (its frontend section, including the e2e
     rule above).
3. **The `api/` split, and B2 everywhere.** Waits for #212 and #214 to land
   or close.
   - Every remaining fetcher moves onto `http.ts` in its router's module, and
     `client.ts` is deleted.
   - The shared leaves batch 2 left behind (`Th`, `ConceptInfo`,
     `signalWording`, `StandaloneNote`, `types.ts`, `format.ts`) move to
     `shared/`, and the `PutLab.tsx` re-export goes.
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
     - `test_frontend_explained_headers.py`'s `WRAPPERS` and
       `test_the_wrappers_carry_the_concept_button` (`Th.tsx`);
     - the comment at `e2e/ranking.spec.ts:484` ("A tab round trip unmounts
       the Workspace"), false since batch 2; its test stays;
     - the mentions of `src/api/client.ts` at `frontend/README.md:67` and
       `e2e/fixtures/mock-api.ts:31`.
   - It may be two PRs, the shared moves first, if one is too large to
     review.
   - `docs/STANDARDS.md` §c (`:122-123`) and §d (`:140-141`) name `api/` in
     place of `frontend/src/types.ts`, and say the models are mirrored from
     wherever the backend defines them, not only from `contracts/`. §d's
     drift check stays a future addition. `docs/STANDARDS.md:14`, which names
     `frontend/src/api/client.ts` as the typed API client, names `api/`
     instead, and the end-state list at `:9` drops `frontend/src/types.ts`.
   - Guarded: `docs/STANDARDS.md`, `ARCHITECTURE.md`.

**Batches 4 to 11 are one PR per surface.** Each moves its files to its
folder, its own reads onto `useResource` or `useAction`, and its pure logic
into `.ts` with Vitest cases. A moved file keeps its local formatters until
batch 12 (Decision 3). They follow batch 2, which creates `shell/` and moves
`ResourceState` to `shared/`. None touches a guarded path: batch 1 words
`ARCHITECTURE.md` to stay true as they land. Batches 4 to 8 touch no file in an
open agent PR, so their order is free, and they may land before or after
batch 3:

4. **`marks/`:** `MarksView`, `MarksChart`, `marksShared.ts`. Every
   non-ready state carries `status`, so `MarksChart`'s 404 and 422 sentences
   stay as they are (`e2e/marks.spec.ts:55`).
5. **`surface/`:** `SurfaceView`, `SmileSection`, and the Surface and Smile
   reads onto `useResource`. `test_frontend_explained_headers.py` names
   `views/SurfaceView.tsx`. **B4:** `SmileSection`'s `num` prints a true
   minus through `fmtFixed` (keeping its `—` for null), with a Vitest case;
   `e2e/smile.spec.ts:41` changes to `−0.0329`. `SmileSection.tsx:239`
   formats `risk_reversal_25` with bare `toFixed` too, so it gets the same
   minus and `e2e/smile.spec.ts:43` changes to `−4.1 pts`.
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
   `test_frontend_explained_headers.py`'s
   `test_a_regression_in_a_converted_file_is_caught` reads `BakeOff.tsx`
   (`:131-139`), so its path follows.
10. **`screen/`,** after #212: `RankingStrip`, `BestReturnTable`, `rankOrder`
    and `rankShade`.
11. **`tape/`,** after batches 4, 5, 6, 9 and 10 (and so #212 and #214): the rest of the Workspace's panels (including
    `MemoryTeaser`), `StrikeBuild`'s `PREVIEWS` onto a resource, and
    `NameSignals` and `NameCoverage` off `useRead`. `useRead.ts` is deleted,
    and the `NameCoverage`/`MarksChart` crossing is resolved (Decision 3).
    `WorkspaceView` becomes the shell's composition of `screen/` and `tape/`.
    Every remaining shell read, `ACCURACY_CACHE` and `SIGNAL_STRIP_CACHE`
    included, moves onto `useResource`, and `useCachedResource` and
    `ResourceState` are deleted (Decision 2). The prefetch moves onto
    `warm` with the backtest and verdict reads; a new positive e2e shows that,
    once the prefetch's responses have landed, a click onto a prefetched combo
    sends no `/api/putlab/backtest` request **with that combo's params**
    (filtered by query params, as `e2e/strike-rule.spec.ts:143-160` does: the
    click starts a new prefetch round for the combo's uncached neighbours, so
    an unfiltered "no request" is false for correct code). It is
    mutation-checked: with the prefetch disabled it must go red. Today only the negative case is pinned
    (`e2e/strike-rule.spec.ts:143`, no prefetch in delta mode).
    `test_frontend_explained_headers.py` names `Ledger.tsx`.

And then:

12. **Last:** the local formatters fold into `shared/format.ts` where their
    output is identical (Decision 3). The two groups named there are a
    snapshot at `bb42273`; this batch re-diffs every formatter before folding.
    `components/` is gone, so
    `architecture.test.ts` drops its migration clause. `ARCHITECTURE.md`'s
    frontend section is rewritten to the end state. Guarded:
    `ARCHITECTURE.md`.

**The wait graph.** "After" means landed (a PR: landed or closed).
- 1 after 0.
- 2 after 1, and after #212 or #214 if its e2e rescoping reaches
  `ranking.spec.ts`, `strike-rule.spec.ts` (#212) or `bakeoff.spec.ts`
  (#214).
- 3 after 2, #212 and #214.
- 4 to 8 after 2, in any order, before or after 3.
- 9 after 2 and #214. 10 after 2 and #212.
- 11 after 4 (the `MarksChart` crossing), 5 (the Surface and Smile reads off
  `useCachedResource`), 6 and 9 (`ResourceState`'s importers in `regime/`,
  `RegimeView.tsx:8`, and `bake-off/`) and 10 (the Workspace composes
  `screen/`), and so after #212 and #214.
- 12 after all the others.

**While these batches land, no new read, cache or status union is added the
old way.** Until batch 1 lands, a new read follows `ARCHITECTURE.md`'s "New
Put Lab panel" row. From batch 1 on, it is a resource on `useResource`, or an
action on `useAction`, in its surface's folder if that folder exists.

## Consequences

- **The page says why.** From batch 3, every `ApiError` carries the
  server's own reason, which the server already writes for exactly that
  purpose. The Portfolio and the Bake-off still rewrite it into a status-only
  sentence until batches 8 and 9; `MarksChart` keeps its own wording for 404
  and 422 by design (Decision 2).
- **A failed read is a state the page shows,** never a spinner (B1). A
  migrated surface cannot regress into one, because the hook has no such
  state.
- **The reader keeps their place.** A built Portfolio, a Bake-off run and a
  Book plan survive a look at another tab (B3), at the cost of keeping each
  visited tab's DOM in the page.
- **The boundaries are tested, not remembered.** `architecture.test.ts`
  enforces the import graph, and CI starts running oxlint and Vitest.
- **The cost is review time and test churn.** Thirteen or fourteen PRs (batches 0 to
  12, and batch 3 may split; the Glossary rides with the Pitch). Seven change a backend test that reads
  a frontend path, so none can be the cleanup agent's. Each is
  adversarially reviewed before its push. That review is the only reader the
  surface batches get, because they auto-merge on green. Batches 0, 1, 2, 3
  and 12 are guarded and are merged by the session after review.

### Rejected

- **Lifting every tab's state into the shell**, as `rankSort` was. The shell
  would own the Portfolio's legs, the Bake-off's runs and the Book's inputs,
  the opposite of splitting it. `<Activity>` keeps each tab's state where it
  is declared.
- **Generating the types (`openapi-typescript`).** It is a new dependency, and
  it reverses STANDARDS §d's hand-mirroring choice.
- **`node --test` instead of Vitest.** It runs `format.ts` and `chart.ts`
  today. It cannot resolve an import without its `.ts` extension, though
  (`rail.ts` imports `./types`), so every tested module's imports would
  change. Vitest reuses the Vite config already here.
