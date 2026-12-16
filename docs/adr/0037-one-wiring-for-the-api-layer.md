# 37. One wiring for the API layer: dependencies, errors, memos and routers by surface

Date: 2026-12-16

## Status

**Accepted.** Dio approved the upgrade on 2026-12-16, asking for a backend that
is "well wired and modernly made, with controllers and the such". This ADR fixes
the target shape and the order of the batches that reach it. It changes no
layering contract, no URL and no response shape. It builds on `docs/adr/0009`
(point in time), `0021` (desk vocabulary), `0022` and `0023` (who may merge
what), `0032` (the Deribit no-reader rule) and `0035` (the frozen
Fama–MacBeth code).

## Context

The safety rails in `src/tail_lab/api/` hold:
- every endpoint has a typed return model, and none returns a `dict`;
- `HTTPException` is raised only inside `api/`;
- startup uses `lifespan`, and the endpoints are plain `def`, which is right
  for blocking pandas work.

The wiring around those rails was never shared, so every router re-does it.
Measured on `3ba98e3` (origin/main, 2026-12-16):

- **One file carries most of the API.** `api/putlab_routes.py` is 1,634 lines
  with 20 of the API's 35 endpoints and 12 module-level caches, plus the
  `_SCREEN_SLOT` lock.
- **Eight `get_lake_store` providers, three behaviours.** Three are
  `lru_cache`d separately (`main.py:122`, `putlab_routes.py:277`,
  `ingest_routes.py:70`), so one process holds three `DeltaLakeStore`s, each
  with its own frame cache, on a 1 GB VM. Two delegate to putlab's
  (`coverage_routes.py:65`, `vol_surface_routes.py:36`). Three build a fresh
  store per request (`marks_routes.py:46`, `deribit_routes.py:72`,
  `putlab_memory_routes.py:56`) and so throw the store's caches away; the
  comment at `coverage_routes.py:66-68` measured that at 3.9–5.1 s per request
  on Tigris. `POST /api/putlab/memory/record` still pays it.
- **The wall clock is read by hand in eleven places.** These are the clock
  ADR 0009 governs:
  - `as_of or dt.datetime.now(dt.UTC).date()` is written out in six route
    modules (`putlab_routes`, `putlab_memory_routes`, `main`, `marks_routes`,
    `coverage_routes`, `vol_surface_routes`);
  - `ingest_routes` and `deribit_routes` each define their own `_utcnow`;
  - `marks_routes.py:89` reads today's UTC date again to choose a TTL;
  - `warm_leaderboard_daily` defaults its `now` parameter to
    `lambda: dt.datetime.now(dt.UTC)` (`putlab_routes.py:839`), while the
    `warm_leaderboard` it calls reads the date again through
    `_resolve_as_of(None)`;
  - `ingest_routes.py:280` reads `dt.date.today()`, which is the **local**
    date, for the option-chain status's `stale_days`. Every other reader is
    UTC, so this is a latent defect: on a host whose zone is not UTC the
    count is off by a day for part of each day. Its test,
    `tests/test_api_ingest.py:241`, asserts against `dt.date.today()` too, so
    it cannot see the difference.
- **Settings and auth are not injected.** `config.get_settings()` builds a new
  `Settings()` at each of its 22 call sites, so a test can change them only by
  patching a module global. `auth.require_bearer_token` is called directly, so
  tests patch `tail_lab.api.auth.get_settings` instead of overriding a
  dependency (its own docstring says so).
- **The asset name is not validated.** The ticker is pasted into the table
  path: `?asset=../../outside` reaches `DeltaLakeStore._table_uri` as
  `<lake>/bronze/ohlcv_../../outside`. That one still resolves inside the lake
  (`<lake>/bronze/outside`), but with two more `..` segments the path resolves
  outside the lake root. This is on the local-disk backend; on S3 the key is
  concatenated, not resolved. It is a read and returns 404 today, but nothing
  stops it.
- **A bug comes back as "not found".** `KeyError` and `IndexError` are
  `LookupError`s, and the API has 27 `except LookupError` clauses (19 in
  `putlab_routes.py`). 15 of them raise a 404. The other 12 are fallbacks that
  swallow the error and carry on: `return None`, a snapshot id of
  `"unknown"`, `continue`, an empty frame. A `KeyError` caught by a fallback
  does not even surface as a 404: it silently becomes a missing input. Patching `compute_put_backtest` to raise
  `KeyError('close')` returns `404 {"detail": "'close'"}` from
  `/api/putlab/backtest`, and `/api/putlab/regimes` does the same.
  `research/dividends.py` already lets a `KeyError` through ("a store bug (a
  missing column), not an absent snapshot") before catching `LookupError`;
  the API does not. "Not known as of this date" has no
  type of its own: `research/` has 22 bare `raise LookupError` and three typed
  subclasses (`BronzeSnapshotMissing` in `lake/store.py`, `OverlayDataMissing`,
  `NoCreditHistory`).
- **Four caching conventions.** `RefreshingMemo` (4 instances), bare
  `dict[key, (expiry, value)]` TTL caches (8 in `putlab_routes.py`, with no
  eviction, no size bound and no single flight), `marks_routes`' own cache
  (two TTLs, a size bound and one global lock), and `_PLAN_CACHE`, which
  empties itself at 256 entries and is the reason for two of the module's
  three `Any`s and both its `type: ignore`s. The tests
  clear 12 caches by private name in one fixture (`tests/test_api_putlab.py`)
  and a different 7 in `_clear_putlab_caches`. `AGENT_TODO.md` told the agent
  to copy "a TTL memo shaped like `_SWEEP_CACHE`".
- **Research work happens in routes.** The backtest's buy-and-hold benchmark,
  the roll schedule's per-leg sigma and dividend reads, the Surface's dividend
  fallback, the coverage calendar analytics and the memory route's `run_id`
  provenance all run in `api/`. There they sit under neither the 90%
  `research/` coverage floor nor the adversarial look-ahead test rule
  (`docs/STANDARDS.md` §a). Several are as-of reads.
- **Not `Annotated` style.** ruff's `FAST002` reports 127 dependencies in
  `api/` written as `= Depends(...)`/`= Query(...)` defaults; `Annotated` is
  used once (`coverage_routes.py:119`). The `B008` ignore in `pyproject.toml`
  exists only for that style.

## Decision

1. **`api/deps.py` owns every shared input.** Each is an `Annotated` alias, so a
   route signature reads as a list of what it needs:
   - **`LakeStoreDep`:** one `lru_cache`d provider. The lifespan warm takes
     its store from the same provider, so the warm fills the cache the routes
     read. Tests override this one key.
   - **`SettingsDep`:** `Settings` as a dependency, so tests override one key
     instead of patching module globals. It is **not cached**: it still reads
     fresh per request, as `auth.py`'s docstring promises, so a rotated token
     needs no restart. Building a `Settings` is cheap next to any route here,
     and that promise is worth more than the saving. `config.py` stays the
     only reader of the environment.
   - **`MemoryDep`, `FeedbackDep`, `QuarantineDep`:** the blob-backed stores,
     on the same pattern.
   - **One clock, `get_now()`,** returning `dt.datetime.now(dt.UTC)`, and
     `NowDep` over it, which yields that datetime value (not a callable). It
     is the only **wall or calendar** clock in `api/`:
     the ingest and Deribit `_utcnow` seams (the Deribit one also serves its
     status read, `deribit_routes.py:202`), marks' TTL choice, the daily
     warm's `now` default and the chain status's local `dt.date.today()` all
     become it. The
     `time.monotonic` clocks that measure TTLs and durations (`memo.py`,
     marks, ingest, putlab) are not calendar clocks and stay monotonic.
   - **`AsOfDep`:** the single as-of resolution, `as_of or now.date()` over
     `NowDep`. An omitted `as_of` therefore resolves to exactly today's
     `dt.datetime.now(dt.UTC).date()`. Code outside a request (the daily
     warm, which today calls `putlab_routes._resolve_as_of(None)`) takes a
     `now` callable as a parameter defaulting to `get_now`, so a test hands
     it a fake clock rather than patching a module global.
     `warm_leaderboard_daily` and the `warm_leaderboard` it calls share
     **one** `now` parameter: the
     daily loop's `now` is the clock each warm resolves its date from, so the
     loop's schedule and the warmed date cannot disagree.
   - **Two routes resolve `as_of` without `AsOfDep`,** because it does not
     arrive as their own query parameter: `portfolio` reads it from the
     request body, and the signal-test routes receive it inside their
     `_SignalTestRequest` dependency. Both take `NowDep` directly and resolve
     `as_of or now.date()`, so they share the one clock.
   - **The clock tests move with it.** `tests/test_point_in_time_clock.py`
     rebinds `tail_lab.api.main.dt` to test the UTC default, and
     `tests/test_api_putlab.py` patches `putlab_routes._resolve_as_of` to test
     the warm across midnight. Once the resolution leaves those modules, the
     warm test fails loudly (`monkeypatch.setattr` refuses a missing name).
     The clock test is the dangerous one: it would **pass while testing
     nothing** for as long as `main` still imports `dt`. The batch that moves a resolution moves
     its test onto the one clock (a dependency override of `get_now` for
     requests, the `now` parameter for the warm), and checks that the test fails when the
     resolution is broken.
   - **`AssetQuery`:** the ticker, checked against a pattern and lowercased
     before any route sees it. The pattern starts from the one
     `coverage_routes.py:119` already applies,
     `^[A-Za-z][A-Za-z0-9.\-]{0,9}$`. A ticker that fails it is a 422, never a
     lake path.
   - **`RequireToken`:** `require_bearer_token` as a dependency over
     `SettingsDep`, so tests override settings instead of patching a module
     global. It is defined in `api/auth.py`, beside the policy, not in
     `deps.py` (see batch 2 on the import cycle). The policy in its docstring
     (404 when unset, 401 when wrong, constant-time compare, fresh read) is
     unchanged.

2. **`DataNotKnown(LookupError)` is what "not known as of this date" means.**
   - `DataNotKnown` is defined in `lake/store.py`, beside `BronzeSnapshotMissing`.
     `lake/` must subclass it and may import only `contracts/`, and every
     reader of it (`research/`, `api/`) sits above `lake/`.
   - `BronzeSnapshotMissing`, `OverlayDataMissing` and `NoCreditHistory`
     become subclasses of it, and the bare `raise LookupError` sites in
     `research/` and in `lake/store.py` become `DataNotKnown` or one of those.
   - **A missing record is not "not known as of".** `lake/blob_store.py`
     raises `LookupError` for an absent blob (`read_json`), which is how the
     feedback route's 404 for an unknown record id arises. That becomes a
     separate `BlobNotFound(LookupError)` in `lake/blob_store.py`, with its
     own 404 handler. A feedback record has no as-of date, so it must not be
     a `DataNotKnown`. The two readers that catch it today
     (`FeedbackStore.resolve` via the route, and `HypothesisMemory.lookup`,
     which returns `None`) narrow to `BlobNotFound` in the same change.
   - **A missing column is unchanged, and out of scope.** The store raises
     `KeyError` when a requested column is absent, which `lake/store.py:72`
     calls "not a fault but an absence (`LookupError`/`KeyError`)". It does so
     from `_scan_history` (`store.py:524`, reached by
     `read_bronze_history_as_of`) and from `read_bronze_columns_as_of`
     (`:606`), and pandas raises it on the warm-cache path (`:597`). The
     research-level fallbacks that rely on this stay as they are. Several are
     graceful on purpose: `quote_coverage.py:301`, `accuracy.py:482` and
     `:575-585`, and the per-name `try` blocks at `metric_screen.py:345` and
     `portfolio.py:206`, which a missing dividend column reaches through
     `dividends.py:155`.
   - **The open tension is a future decision.** Five modules take the
     opposite view: `dividends.py`, `contribution_plan.py`,
     `hedge_overlay.py`, `index_leg.py` and `model_plan.py` re-raise
     `KeyError` ahead of their `except LookupError` handler as "a store bug,
     not an absent snapshot". Which view is right is not this ADR's
     question; this upgrade does not need it settled.
   - **One consequence is declared here.** Once batch 7 removes the route
     translators, a `KeyError` (a missing column) that reaches a route
     surfaces as a 500, not a 404. Schema drift in bronze is a contract
     violation, so 500 is the right answer.
   - Handlers are registered once, on the app: `DataNotKnown` → 404,
     `UnreachableDeltaError` → 422, and a named error replacing the portfolio
     route's bare `except ValueError` → 422.
   - **Translators go last.** A route-level `except LookupError` → 404 may be
     removed only after **every** raise site its call can reach raises
     `DataNotKnown`. Removed any earlier, a "no data" case still raising a
     bare `LookupError` stops being a 404 and becomes a 500. For example,
     `putlab_routes.py:1172` reaches `metric_screen.py:432`, which is held for
     #214, and `putlab_memory_routes.py:92` wraps `regime_verdict`, also held
     for #214. Reachability is not worth tracing route by route, so the rule
     is simpler: **no translator or fallback is removed or narrowed until the
     repo-wide check that `research/` and `lake/store.py` hold no bare
     `raise LookupError` is in place and green** (batch 7). Until then the
     translators stay, and the `DataNotKnown` handler sits behind them doing
     nothing.
   - **No handler is ever registered for bare `LookupError`, or for bare
     `ValueError`.** Either would turn a stray `KeyError` or `ValueError`
     anywhere in the app into a 404 or 422, which is the defect this decision
     removes. A bug is a 500 with a logged traceback.
   - The 12 fallback clauses in `api/` narrow from `except LookupError` to
     `except DataNotKnown` under the same rule, in batch 7, so an
     `IndexError` or a stray `KeyError` stops becoming a `None` or an
     `"unknown"` snapshot id. A fallback that names `KeyError` explicitly
     (`_cached_replications`' `(LookupError, KeyError)`) is handling the
     store's missing-column absence on purpose and keeps that name. The
     `BlobNotFound` readers are the one exception to the timing: `read_json`
     is the only raise site they reach, so they narrow in batch 3.

3. **One memo type.** Every cache in `api/` is a `RefreshingMemo` (`api/memo.py`).
   - Where today's behaviour is a plain TTL, the memo is a `RefreshingMemo`
     built with `fresh_s == serve_stale_s`. That serves nothing past its TTL
     and keeps single flight. There is no separate TTL type. A memo has one TTL, so a cache with two
     becomes two memos. A per-request cache must **not** quietly
     become stale-while-revalidate: that would break the "at most one ingest
     old" policy the hedge-overlay cache states.
   - Every memo sets `max_entries`, since keys include free floats and typed
     tickers.
   - Memos are typed generics. That removes the two `Any`s `_PLAN_CACHE`
     accounts for (its value type and `_plan_cache_get`'s return) and both
     `type: ignore`s; the third `Any`, `_plan_outcome_fields(plan: Any)`,
     is typed as the union of the two plan results in the same change.
   - A module-level registry records every **`api/`** memo, and one
     `reset_all()` is what tests call for them. No test reaches an `api/`
     cache by its private name.
   - The registry deliberately does **not** cover the research-level memos
     keyed on `(store.location, snapshot_id)` (`dividends.py`,
     `quote_fills.py`). They are already point-in-time safe, `research/`
     cannot import `api/`, and the tests that clear them by private name keep
     doing so. Folding them in would be a separate change.

4. **Read routers by surface, under `api/routers/`.** Each is an
   `APIRouter(prefix=..., tags=[...])` named with a word from ADR 0021 §3's
   closed list (Screen, Tape, Marks, Book, Blotter, Carry, Surface, Regime,
   Prior Art, Bake-off, Pitch). No new word is introduced, so no §3 argument
   is needed; "Workspace" is not on the list and is not used. The starting
   split:
   - `screen`: the ranking (`leaderboard`) and `universe`, plus the daily
     warm, which `main.py` today imports from a routes module;
   - `bake_off`: `metric-screen` and both `signal-test` routes;
   - `tape`: `backtest`, `sweep`, `accuracy`, `cadence`, `strike-preview`
     and `data-quality`, the reads behind the strategy tape;
   - `regime`: `regimes`, `regime-verdict` and `/api/vix/stretch` (today in
     `main.py`; `RegimeView.tsx` reads it);
   - `surface`: the Surface and `vol-surface`;
   - `marks`: `marks` (today `marks_routes.py`) and the per-name `coverage`
     grid (today `coverage_routes.py`). Its only reader, `NameCoverage.tsx`,
     draws it with the Marks tab's `MarksChart`. It is rendered on the
     Workspace view, though, so batch 5 may place it in `tape` on that
     evidence;
   - `blotter`: both `roll-schedule` routes, the order-intent output ADR 0021
     §2 lists under Execution;
   - `book`: `hedge-overlay`, both `book-plan` routes and `portfolio`;
   - `prior_art`: the two hypothesis-memory routes (today
     `putlab_memory_routes.py`; ADR 0021 names the 0015 verdicts Prior Art).

   Batch 5 may move a read endpoint to a different router on the evidence of
   which tab reads it, but only to a closed-list word.

   **The write and admin routes are not surfaces and stay where they are:**
   `ingest_routes.py`, `feedback_routes.py` and `deribit_routes.py`, with
   `auth.py` beside them. `deribit_routes.py` in particular must not move or
   be renamed. ADR 0032's no-reader rule is enforced by module name, in
   `tests/test_api_deribit_routes.py::test_only_the_write_path_imports_the_deribit_contract`
   and in `pyproject.toml`'s import-linter `ignore_imports`. A rename would
   need both changed, and `pyproject.toml` is a guarded path.

   `/api/health` stays in `main.py`: it is the platform's liveness probe, not
   a surface.

   **No URL changes**, so the frontend client and the e2e fixtures are
   untouched. **Logger names do not change either** (`tail_lab.api.putlab`,
   `tail_lab.api.marks`, ...): tests capture by them and the log searches
   depend on them. A route calls a shared function, never another route
   (`putlab_roll_schedule_marked` calls `putlab_roll_schedule` today).

5. **A route does four things.**
   1. Receive its inputs through dependencies.
   2. Make one call into `research/`.
   3. Keep its `code_sha` stamps exactly as they are today.
   4. Log the run (`docs/STANDARDS.md` §f).

   Orchestration moves to `research/` functions whose results carry their own
   snapshot ids, as `PutBacktestResult` already does. There it falls under the
   90% floor and the look-ahead test rule. A log line built from a result
   becomes a method on the result (the hedge overlay's `log_event` call is 52
   lines, most of them comprehensions).
   Where each item lands:
   - the backtest's benchmark, the roll schedule's per-leg reads, the coverage
     analytics, the Book's reads and the Surface's dividend fallback each move
     in a batch-6 step;
   - **`code_sha` stamping stays exactly as it is today.** It is stamped in
     several ways (`model_copy`, constructor arguments, log fields), and
     unifying them is not part of this upgrade. A moved route keeps its
     stamps verbatim, and **no response gains or loses a field**, so the
     hand-mirrored `client.ts` does not change;
   - **stays:** the memory route's `run_id` provenance. It assembles the
     run's identity from snapshot ids the research result already carries,
     which is stamping, not research;
   - **stays:** the option-chain write in `ingest_routes.py`. It is not
     research, and `api/` may not import `ingestion`, so it cannot move to
     `research/`. Moving it to another `api/` module would buy nothing, so
     this ADR leaves it where it is.

6. **Ruff `FAST` is switched on last**, once the signatures are rewritten, so
   it lands with zero findings. The `B008` ignore goes in the same change.
   That ignore covers more than `api/`: `B008` also fires on a
   `rule: StrikeRule = ByDelta(0.10)` default in
   `tests/test_research_backtest_signal_test.py:159`, so that test's default
   moves to a module-level constant in the same PR. From then on the
   `Annotated` style is enforced, not remembered.

### Left alone, on purpose

- **`walk_forward.py` and `beyond_vol.py`.** ADR 0035 pins `beyond_vol.py` by
  sha256, and the test pins what it imports from `walk_forward.py` by an AST
  digest (`tests/test_research_backtest_beyond_vol.py`). Moving any helper in
  that closure turns the test red, and re-pinning it needs a new ADR. The one
  bare `raise LookupError` in `walk_forward.py` is in `_make_calendar`, outside
  the frozen closure; converting it must still run that test.
- **Plain `def` endpoints.** Everything underneath blocks (DuckDB, delta-rs,
  pandas). FastAPI runs a plain `def` in its threadpool; an `async def` would
  block the event loop.
- **`RefreshingMemo` itself.** Single flight, stale-while-revalidate and warm
  are the right design. This ADR standardises on it rather than replacing it.
- **`lifespan`.** Already the modern startup hook; only its store source
  changes.
- **The layering contracts, the lint ratchet and the coverage floors.**
  Unchanged. The existing `layers` contract already gives the new modules
  their direction.
- **`_SCREEN_SLOT`.** One lock across every memo's compute is the fix for the
  2026-10-08 health-check failure (ADR 0028's amendment). It moves with the
  screen router, unchanged.

### Point-in-time rules every batch keeps

- **The as-of resolution stays exactly `dt.datetime.now(dt.UTC).date()`.** It
  moves into `AsOfDep`; it does not change.
- **Cache keys keep the resolved `as_of`.** A key built before resolution
  (`None`) would serve one day's answer on the next.
- **An as-of read that moves gets a future-partition test** in the same PR:
  seed a bronze partition after the request's `as_of`, and assert the result
  does not see it. This applies to the backtest benchmark, the roll schedule's
  per-leg reads, the Surface's dividend fallback, the coverage analytics, and
  the Book's as-of `_snapshot` reads (`putlab_routes.py:1426-1428,
  1536-1538, 1613-1614`), and to the price loaders if they leave
  `put_roll.py`.
- **The store's caches are already shared without a lock.**
  `DeltaLakeStore`'s frame and history caches are unlocked `OrderedDict`s
  (`lake/store.py`, around lines 309–316 and 475–483), so a `move_to_end`
  racing a `popitem` can raise `KeyError`. That race is possible **today**:
  the putlab store is already shared by FastAPI's threadpool, the startup
  warm thread and the memos' background refreshes. Batch 1 widens the
  sharing, so batch 1 adds the lock, or shows why none is needed.

### Rollout

Each batch is one PR (batch 6 is five), built locally and pushed once.
**Every batch is adversarially reviewed before it is pushed** (Dio,
2026-12-16). Review cannot wait for the PR: a batch that touches no guarded
path auto-merges and deploys as soon as CI is green (ADR 0016, 0025).

**A batch that touches a guarded path is merged by the session, after that
review.** This is a stated exception to `docs/adr/0022` and to `CLAUDE.md`'s
rule that guarded-path changes "need a human-merged PR". Dio granted it on
2026-12-16, choosing "I merge after review" for this upgrade's guarded PRs.
It covers ADR 0037's batches only; ADR 0022 is otherwise unchanged. **None is
work for the weekly cleanup agent**: its rule is that `tests/` pass unchanged
(ADR 0023), and every batch changes test fixtures. The order keeps clear of the
agent PRs open on 2026-12-16: #212 (`putlab_routes.py` near the ranking's
`code_sha` stamp, `ranking.py`, `strike_preview.py`), #214 (`metric_screen.py`,
`regime_verdict.py`) and #216 (`vrp.py`).

The docs change with the code. `ARCHITECTURE.md` and `CLAUDE.md` describe
`api/deps.py`, `api/routers/` and the price loaders' home as not existing yet,
so the batch that creates each one updates both files in the same PR, as the
repo requires for a structural move. `ARCHITECTURE.md` is a guarded path.
**Guarded batches: 0, 1, 5, 7 and 8.**

0. **This ADR**, with the matching `ARCHITECTURE.md`, `CLAUDE.md` and
   `AGENT_TODO.md` corrections. Touches `docs/adr/` and `ARCHITECTURE.md`.
1. **Pilot: `api/deps.py` and `marks_routes.py`.**
   - `deps.py` brings `get_lake_store`, `get_settings`, `get_now`/`NowDep`,
     `AsOfDep` and `AssetQuery`.
   - Marks moves from a fresh store per request to the shared one.
   - Its cache keeps its two-TTL policy as **two plain-TTL `RefreshingMemo`s**:
     `_TODAY`, 30 minutes, `max_entries=8`, for `as_of` on or after today's
     UTC date (a new partition lands at the 21:30 UTC sweep); and `_PINNED`,
     6 hours, `max_entries=24`, for a pinned past date. That keeps the old
     total bound of 32. The route picks the memo by the same
     `resolved >= today` test it uses now.
   - Its global `_LOCK` serialises every marks compute today, across symbols.
     A memo single-flights per key only, so a marks-wide `_BUILD_SLOT` lock
     stays around the compute. Letting two symbols' quote reads run at once
     on the 1 GB VM is a separate change that would need its own measurement.
   - **No memo registry yet.** Until batch 4, marks' tests clear `_PINNED`
     and `_TODAY` directly.
   - **Every cached provider becomes the same function object as
     `deps.get_lake_store`:** `putlab_routes.py:277`, `main.py:122` and
     `ingest_routes.py:70`. So the process holds one store, and existing test
     overrides on any of those names override them all until their batch
     rewrites them. `tests/test_api_putlab.py:440` patches
     `main.putlab_lake_store`, a name that goes away, so it is renamed to
     `main.get_lake_store` in this batch. `tests/test_api_memo.py:390`
     patches `main.putlab_lake_store` too, and is renamed along with it.
   - The store-cache lock lands here, since this is the first batch that widens
     sharing.
   - Measure a marks request cold and warm, before and after, and put the
     figures in the PR.
   - It creates `api/deps.py`, so it updates `ARCHITECTURE.md`'s `api/`
     block, its "New API endpoint" row (whose store pointer becomes
     `deps.get_lake_store`) and the `api/` bullet under `CLAUDE.md`'s "partly
     aspirational" heading, to match. Guarded.
2. **Deps everywhere outside `putlab_routes`:** `main`, `coverage`,
   `vol_surface`, `putlab_memory` (which ends the cold verdict recording),
   `deribit`, `feedback`, `ingest`, and auth as a dependency.
   - **Auth tests move with it.** Once `RequireToken` reads `SettingsDep`, a
     patch of `tail_lab.api.auth.get_settings` no longer reaches the policy.
     The worst case is `test_token_unset_is_404`
     (`tests/test_api_deribit_routes.py:166`): the default token is `None`,
     so it would still pass with the gate's patch doing nothing. Only the
     route-level tests move to overriding `deps.get_settings` in this batch:
     - `tests/test_api_deribit_routes.py:89, 166, 472`;
     - `tests/test_api_feedback.py:36`;
     - `tests/test_api_ingest.py:49`.

     `tests/test_api_auth.py:14, 44, 56` cannot: they call
     `require_bearer_token(...)` directly, and `dependency_overrides` only
     works inside FastAPI's dependency solver, so an override would leave
     `:56` (the freshness test) exercising nothing but its own lambda. These
     direct-call tests instead pass a `Settings` (or the token) straight to
     the policy function, or go through a `TestClient`. Freshness of settings
     is pinned by batch 1's
     `tests/test_api_deps.py::test_settings_are_read_fresh_on_every_request`.

     `tests/test_api_auth.py:71` is an identity check
     (`module._require_token is require_bearer_token`) and changes to check
     that each token route depends on `RequireToken`. **Every unset-token
     test must be shown to fail when the gate is removed**: delete the 404
     branch, watch the test go red, then restore it.
   - **Import cycle:** `RequireToken` needs `SettingsDep` from `deps.py`. If
     `deps.py` also imported `auth.py` to re-export it, the two would import
     each other. So the edge runs one way: `auth.py` imports `deps`
     (`get_settings`) and defines `RequireToken`, routes import it from
     `auth`, and `deps.py` never imports `auth`.
   - The ingest and Deribit `_utcnow`s and the chain status's local
     `dt.date.today()` become `get_now`.
   - The tests move to the one clock in the same PR:
     - the 7 `monkeypatch.setattr(deribit_routes, "_utcnow", ...)` in
       `tests/test_api_deribit_routes.py`;
     - the 2 string-path patches of `tail_lab.api.ingest_routes._utcnow`
       (`tests/test_api_ingest.py:506, 834`);
     - `tests/test_api_ingest.py:241`, which must assert against the UTC
       date;
     - `tests/test_point_in_time_clock.py` (Decision 1).
3. **`DataNotKnown`, `BlobNotFound` and the handlers.**
   - Register the handlers and convert raise sites only in files no open PR
     touches. `ranking.py`, `strike_preview.py`, `metric_screen.py`,
     `regime_verdict.py` and `vrp.py` wait for #212, #214 and #216 to land or
     close.
   - **Remove no translator and narrow no fallback**, except the
     `BlobNotFound` readers.
4. **`putlab_routes` in place:** deps and memos, before any split. Its
   translators and fallbacks stay. It waits for #212, or leaves the ranking
   route's stamp-and-log block alone.
   - The warm's clock moves here: `warm_leaderboard_daily`'s `now` default
     and `warm_leaderboard`'s `_resolve_as_of(None)` become the one `now`
     parameter, defaulting to `get_now` (Decision 1). The midnight-crossing
     warm test passes a fake `now` instead of patching `_resolve_as_of`.
   - **The memo registry and `reset_all()` land here**, covering
     `putlab_routes`' memos, marks' two and `vol_surface_routes._SURFACE_MEMO`
     (`vol_surface_routes.py:31`).
   - The tests that change:
     - the two hand-kept cache-clearing lists, marks' direct clears and
       `tests/test_api_vol_surface.py:36, 42`'s
       `vol_surface_routes._SURFACE_MEMO.clear()` become `reset_all()`;
     - `test_accuracy_never_404s_even_with_nothing_to_report`
       (`tests/test_api_putlab.py:1037`) sends `asset=nosuchticker`, 12
       characters, which `AssetQuery` rejects with a 422. It switches to a
       valid unknown ticker (`zzzz`) and keeps its guarantee: a 200 with
       `applicability: unmeasured`. The pattern is not widened to fit it.
     - tests that drive a cache by `.get`/`[key] =` on a private dict move
       to the memo's API;
     - `test_the_plan_cache_starts_over_instead_of_growing_per_keystroke`
       (`tests/test_api_putlab.py:1709`) pins the "starts over at 256"
       behaviour that `max_entries` eviction replaces, so it is rewritten to
       pin the bound instead.
5. **The split into `api/routers/`.** Verbatim moves only, with
   `ARCHITECTURE.md` updated in the same PR (guarded, so merged by the
   session after review). Do it on
   a day when no agent PR touches `putlab_routes.py`. It does not touch
   `deribit_routes.py`, so it does not touch `pyproject.toml`. A PR that did
   move it would add `pyproject.toml` to its guarded paths and would have to
   keep ADR 0032's test meaningful.
   - **No re-export shim.** The old module names go away, and every test
     patch moves with the code it patches: `tests/test_api_putlab.py` has 32
     `monkeypatch.setattr` calls on `putlab_routes` or its memos (an AST
     count, as of 2026-12-17).
6. **Orchestration into `research/`, one PR per step:**
   1. the coverage analytics first (in `marks`): calendar arithmetic over
      sessions it already reads through `load_ohlcv_series`, so the
      lowest-risk move, though it still gets a future-partition test;
   2. `tape` (the backtest's benchmark, with its look-ahead test);
   3. `blotter` (the roll schedule's per-leg reads);
   4. `surface` (the Surface's dividend-fallback policy, with a
      future-partition test);
   5. `book` last.
7. **The remainder, in this order, once #212, #214 and #216 are gone:**
   1. convert the last raise sites;
   2. add the check that `research/` and `lake/store.py` hold no bare
      `raise LookupError`;
   3. only then remove every translating `except` and narrow the `api/`
      fallbacks (Decision 2); research-level fallbacks are untouched;
   4. move the price loaders out of `put_roll.py`. Their files import them,
      which is why this waits. The move updates `ARCHITECTURE.md`'s
      `put_roll.py` entry, so the batch is guarded.

   Steps 1–3 may be their own PR if the loader move is large.
8. **Ruff `FAST` on, `B008` ignore off**, with the one `B008` in
   `tests/test_research_backtest_signal_test.py` fixed in the same PR.
   `pyproject.toml` is guarded, so the batch is merged by the session after
   review.

**While these batches land, no new cache and no new `get_lake_store` provider
is added the old way.** A new cache is a bounded `RefreshingMemo`
(`max_entries` set; in the registry once batch 4 lands), and a new route takes
its store from the one shared provider (`putlab_routes.get_lake_store` until
batch 1, then `deps.get_lake_store`).

## Consequences

- **One store per process** instead of three cached and three thrown away,
  which matters on a 1 GB VM, and the memory route stops reading cold.
- **A bug reads as a bug.** A `KeyError` that reaches a route becomes a
  logged 500 rather than a 404 that blames the data (from batch 7).
- **Tests get simpler.** One override key and one `reset_all()` replace the
  two hand-kept lists of private cache names, so a new cache is reset because
  it registered itself, not because someone remembered to add it.
- **More of the as-of logic falls under the look-ahead rule.** Today the
  benchmark and the roll schedule's reads sit in `api/`, outside the rule and
  outside the 90% floor. Moving them is the riskiest part of the plan and the
  part that pays most.
- **The cost is review time.** At least thirteen PRs (batch 6 is five), most
  of them changing tests, so none can be the cleanup agent's. Each is
  adversarially reviewed before its push. That review is the only reader the
  non-guarded ones get, because they auto-merge on green. Batches 0, 1, 5, 7
  and 8 touch guarded paths and are merged by the session after review.

### Rejected

- **Async endpoints.** Nothing underneath awaits. Converting would move
  blocking work onto the event loop, or wrap every call in
  `run_in_threadpool` to get back what a plain `def` already gives.
- **Building gold marts now.** No mart exists (`transforms/marts/` holds only
  `__init__.py`) and nothing outside `lake/store.py` reads or writes silver or
  gold, so every route reads bronze and computes on the request; that is the
  root cause of the caches. Marts would change what the API reads and when it
  is computed, which is a data-architecture decision, not wiring. It needs its
  own ADR.
- **Leaving it as it is.** Each new route copies one of four cache patterns and
  one of three store behaviours, and the `LookupError` → 404 trap is copied
  with it. The backlog was already telling the agent to do exactly that.
