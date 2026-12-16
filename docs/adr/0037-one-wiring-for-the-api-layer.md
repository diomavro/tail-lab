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
- **The point-in-time clock is resolved by hand in eight places.**
  `as_of or dt.datetime.now(dt.UTC).date()` is written out in six route
  modules (`putlab_routes`, `putlab_memory_routes`, `main`, `marks_routes`,
  `coverage_routes`, `vol_surface_routes`), and `ingest_routes` and
  `deribit_routes` each define their own `_utcnow`. This is the clock ADR 0009 governs.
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
   - **One clock, `utc_now()`,** returning `dt.datetime.now(dt.UTC)`, and
     `ClockDep` over it. It is the only clock in `api/`: the ingest and
     Deribit write routes' `_utcnow` seams become it.
   - **`AsOfDep`:** the single as-of resolution. An omitted `as_of` resolves
     to `utc_now().date()`, which is exactly today's
     `dt.datetime.now(dt.UTC).date()`. Code outside a request (the daily
     warm, which today calls `putlab_routes._resolve_as_of(None)`) takes the
     clock as a parameter defaulting to `utc_now`, so a test hands it a fake
     clock rather than patching a module global.
   - **The clock tests move with it.** `tests/test_point_in_time_clock.py`
     rebinds `tail_lab.api.main.dt` to test the UTC default, and
     `tests/test_api_putlab.py` patches `putlab_routes._resolve_as_of` to test
     the warm across midnight. Once the resolution leaves those modules, both
     would pass while testing nothing. The batch that moves a resolution moves
     its test onto the one clock (a dependency override for requests, the
     clock parameter for the warm), and checks that the test fails when the
     resolution is broken.
   - **`AssetQuery`:** the ticker, checked against a pattern and lowercased
     before any route sees it. The pattern starts from the one
     `coverage_routes.py:119` already applies,
     `^[A-Za-z][A-Za-z0-9.\-]{0,9}$`. A ticker that fails it is a 422, never a
     lake path.
   - **`RequireToken`:** `require_bearer_token` as a dependency over
     `SettingsDep`, so tests override settings instead of patching a module
     global. It stays in `api/auth.py`; the policy in its docstring (404 when
     unset, 401 when wrong, constant-time compare, fresh read) is unchanged.

2. **`DataNotKnown(LookupError)` is what "not known as of this date" means.**
   - It is defined in `lake/store.py`, beside `BronzeSnapshotMissing`.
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
   - Handlers are registered once, on the app: `DataNotKnown` → 404,
     `UnreachableDeltaError` → 422, and a named error replacing the portfolio
     route's bare `except ValueError` → 422. The route-level `except` blocks
     that only translate those go away.
   - **No handler is ever registered for bare `LookupError`, or for bare
     `ValueError`.** Either would turn a stray `KeyError` or `ValueError`
     anywhere in the app into a 404 or 422, which is the defect this decision
     removes. A bug is a 500 with a logged traceback.
   - The 12 fallback clauses narrow to `except DataNotKnown`, each in the
     batch that touches its module. A `KeyError` then propagates instead of
     becoming a `None` or an `"unknown"` snapshot id. `_cached_replications`
     names `KeyError` explicitly in `(LookupError, KeyError)`; it loses it.
     A fallback whose research call still raises a bare `LookupError` cannot
     narrow until that raise site is converted, so conversion comes first.

3. **One memo type.** Every cache in `api/` is a `RefreshingMemo` (`api/memo.py`).
   - Where today's behaviour is a plain TTL, the memo is built with
     `fresh_s == serve_stale_s` (call it `TtlMemo`), which serves nothing past
     its TTL and keeps single flight. A memo has one TTL, so a cache with two
     becomes two memos. A per-request cache must **not** quietly
     become stale-while-revalidate: that would break the "at most one ingest
     old" policy the hedge-overlay cache states.
   - Every memo sets `max_entries`, since keys include free floats and typed
     tickers.
   - Memos are typed generics. That removes the two `Any`s `_PLAN_CACHE`
     accounts for (its value type and `_plan_cache_get`'s return) and both
     `type: ignore`s; the third `Any`, `_plan_outcome_fields(plan: Any)`,
     is typed as the union of the two plan results in the same change.
   - A module-level registry records every memo, and one `reset_all()` is what
     tests call. No test reaches a cache by its private name.
   - Research-level memos keyed on `(store.location, snapshot_id)`
     (`dividends.py`, `quote_fills.py`) are already point-in-time safe and
     stay where they are.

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
   - `regime`: `regimes` and `regime-verdict`;
   - `surface`: the Surface, `vol-surface` and `coverage`;
   - `marks`: `marks` (today `marks_routes.py`);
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

   **No URL changes**, so the frontend client and the e2e fixtures are
   untouched. **Logger names do not change either** (`tail_lab.api.putlab`,
   `tail_lab.api.marks`, ...): tests capture by them and the log searches
   depend on them. A route calls a shared function, never another route
   (`putlab_roll_schedule_marked` calls `putlab_roll_schedule` today).

5. **A route does four things.**
   1. Receive its inputs through dependencies.
   2. Make one call into `research/`.
   3. Stamp `code_sha`.
   4. Log the run (`docs/STANDARDS.md` §f).

   Orchestration moves to `research/` functions whose results carry their own
   snapshot ids, as `PutBacktestResult` already does. There it falls under the
   90% floor and the look-ahead test rule. A log line built from a result
   becomes a method on the result (the hedge overlay's `log_event` call is 52
   lines, most of them comprehensions).
   The option-chain **write** is not research and `api/` may not import
   `ingestion`, so it moves to a module in `api/`, not into `research/`.
   `code_sha` is stamped one way, through a dependency and one helper; the
   wrapper response models stay, because the frontend mirrors them by hand.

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
  per-leg reads and the Surface's dividend fallback, and to the price loaders
  if they leave `put_roll.py`.
- **The store's caches are already shared without a lock.**
  `DeltaLakeStore`'s frame and history caches are unlocked `OrderedDict`s
  (`lake/store.py`, around lines 309–316 and 475–483), so a `move_to_end`
  racing a `popitem` can raise `KeyError`. That race is possible **today**:
  the putlab store is already shared by FastAPI's threadpool, the startup
  warm thread and the memos' background refreshes. Batch 1 widens the
  sharing, so batch 1 adds the lock, or shows why none is needed.

### Rollout

Each batch is one PR (batch 6 is four), built and reviewed locally
and pushed once. **None is
work for the weekly cleanup agent**: its rule is that `tests/` pass unchanged
(ADR 0023), and every batch changes test fixtures. The order keeps clear of the
agent PRs open on 2026-12-16: #212 (`putlab_routes.py` near the ranking's
`code_sha` stamp, `ranking.py`, `strike_preview.py`), #214 (`metric_screen.py`,
`regime_verdict.py`) and #216 (`vrp.py`).

0. **This ADR**, with the matching `ARCHITECTURE.md`, `CLAUDE.md` and
   `AGENT_TODO.md` corrections. Guarded paths, so Dio merges.
1. **Pilot: `api/deps.py`, the memo registry and `marks_routes.py`.**
   - Marks moves from a fresh store per request to the shared one.
   - Its cache keeps its two-TTL policy as **two `TtlMemo`s**: one at 30
     minutes for `as_of` on or after today's UTC date (a new partition lands
     at the 21:30 UTC sweep), one at 6 hours for a pinned past date. The
     route picks the memo by the same `resolved >= today` test it uses now.
     Each keeps `max_entries=32`.
   - Its global `_LOCK` serialises every marks compute today, across symbols.
     A memo single-flights per key only, so the pilot keeps a marks-wide lock
     around the compute. Letting two symbols' quote reads run at once on the
     1 GB VM is a separate change that would need its own measurement.
   - The other cached providers become aliases of the `deps.py` one (the same
     function object), so one store serves the process and existing test
     overrides keep working until their batch rewrites them.
   - The store-cache lock lands here, since this is the first batch that widens
     sharing.
   - Measure a marks request cold and warm, before and after, and put the
     figures in the PR.
2. **Deps everywhere outside `putlab_routes`:** `main`, `coverage`,
   `vol_surface`, `putlab_memory` (which ends the cold verdict recording),
   `deribit`, `feedback`, `ingest`, and auth as a dependency. The ingest and
   Deribit `_utcnow`s become `utc_now`, and `test_point_in_time_clock.py`
   moves to override it (Decision 1).
3. **`DataNotKnown` and the handlers.** Convert raise sites only in research
   files no open PR touches; `ranking.py`, `strike_preview.py`,
   `metric_screen.py`, `regime_verdict.py` and `vrp.py` wait for #212, #214
   and #216 to land or close. Remove the translating `except` blocks outside
   `putlab_routes`.
4. **`putlab_routes` in place:** deps, memos and handlers, before any split.
   It waits for #212, or leaves the ranking route's stamp-and-log block alone.
5. **The split into `api/routers/`.** Verbatim moves only, with
   `ARCHITECTURE.md` updated in the same PR (guarded, so Dio merges). Do it on
   a day when no agent PR touches `putlab_routes.py`. It does not touch
   `deribit_routes.py`, so it does not touch `pyproject.toml`. A PR that did
   move it would add `pyproject.toml` to its guarded paths and would have to
   keep ADR 0032's test meaningful.
6. **Orchestration into `research/`, one PR per step:**
   1. `surface` first, starting with the coverage analytics: calendar
      arithmetic over sessions it already reads through `load_ohlcv_series`,
      so the lowest-risk move, though it still gets a future-partition test;
   2. `tape` (the backtest's benchmark, with its look-ahead test);
   3. `blotter` (the roll schedule's per-leg reads);
   4. `book` last.
7. **The remainder:** move the price loaders out of `put_roll.py` once #212,
   #214 and #216 are gone (their files import them); convert the last raise
   sites; narrow the internal fallbacks; and add a check that `research/`
   holds no bare `raise LookupError`.
8. **Ruff `FAST` on, `B008` ignore off**, with the one `B008` in
   `tests/test_research_backtest_signal_test.py` fixed in the same PR.
   `pyproject.toml` is guarded, so Dio merges.

**While these batches land, no new cache and no new `get_lake_store` provider
is added the old way.** A new cache is a `RefreshingMemo` (or `TtlMemo`;
in the registry once batch 1 lands); a new route takes its store from the one shared provider
(`putlab_routes.get_lake_store` until batch 1, then `api/deps.py`).

## Consequences

- **One store per process** instead of three cached and three thrown away,
  which matters on a 1 GB VM, and the memory route stops reading cold.
- **A bug reads as a bug.** A `KeyError` in `research/` becomes a logged 500
  rather than a 404 that blames the data.
- **Tests get simpler.** One override key and one `reset_all()` replace the
  two hand-kept lists of private cache names, so a new cache is reset because
  it registered itself, not because someone remembered to add it.
- **More of the as-of logic falls under the look-ahead rule.** Today the
  benchmark and the roll schedule's reads sit in `api/`, outside the rule and
  outside the 90% floor. Moving them is the riskiest part of the plan and the
  part that pays most.
- **The cost is review time.** Twelve PRs (batch 6 is four), most of them
  changing tests, each read by a human because none can be the cleanup
  agent's. Batches 0, 5 and 8 touch
  guarded paths.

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
