# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Read first

`README.md` is the **canonical specification** — the north-star decision, the two strategies, and the "constitution" of hard principles. `ARCHITECTURE.md` covers layout and the machine-checked layer rule; `docs/DATA_FLOW.md` traces where every number on the screen comes from and what breaks if a source dies; `docs/STANDARDS.md` the engineering bar; `docs/DATA_CONTRACTS.md` the dataset schemas; `docs/adr/` the decisions behind all of it. Changing anything the constitution covers requires a human-approved ADR. Do not restate content from those files here — this file is only commands, gotchas, and doc-vs-code deltas.

## Commands

All make targets invoke the project-local `.venv` directly with `env -u PYTHONPATH` — **never activate the venv or run bare `python`/`pytest`**: the global `PYTHONPATH` points at `~/.local/lib/python3.12/site-packages` and silently breaks venv isolation. This repo is isolated, unlike most siblings in `~/Documents/apps/` which use the system Python.

```bash
make setup         # create .venv, install backend [dev] deps + frontend npm deps
make check         # ALL CI gates: ruff + mypy --strict + import-linter + pytest+coverage + cov-floors
make lint          # ruff check          (make format = ruff format + --fix)
make typecheck     # mypy --strict on src/tail_lab
make import-lint   # import-linter — the layer contracts in pyproject.toml
make test          # pytest with coverage (fail_under=80 overall)
make cov-floors    # >=90% on research/ + transforms/ (run after `make test`; reuses .coverage)
make ingest-vix    # live VIX fetch → bronze (network; never in CI)
make ingest-ohlcv SYMBOL=SPY   # live OHLCV fetch → bronze (default AAPL)
make api           # uvicorn on :8000 — collides with tip_app/paper_app; prefer `launch tail-lab` (:8020/:5175)
make frontend      # Vite dev server
```

Single test:

```bash
env -u PYTHONPATH .venv/bin/python -m pytest tests/test_lake_store.py -k asof -x
```

Frontend (from `frontend/`): `npm run typecheck`, `npm run lint` (oxlint), `npm test` (Vitest, node only: pure modules, the read state machine and `src/architecture.test.ts`'s import graph), `npm run build`, `npm run e2e` (Playwright). CI gates on all five (`docs/adr/0038` Decision 5). On this machine run Vitest as `npx vitest run --maxWorkers=1`. The browser suite is hermetic (it starts its own dev server and mocks every `/api/**` call from `frontend/e2e/fixtures/`), so it needs no lake and no network. A red e2e run blocks the deploy. **Parallel worktrees share its dev-server port (5178, `reuseExistingServer`)**: with two suites running at once, one silently tests the other worktree's code — give each its own server (`npm run dev -- --port 51NN --strictPort`) and run with `PLAYWRIGHT_BASE_URL=http://localhost:51NN`.

## Prior art lives outside this repo

Four third-party systems were read for ideas and are cloned read-only at
`~/Documents/reference/` — `nautilus_trader`, `hftbacktest`,
`kalshimarketmaker`, `quant-portfolio` (~295 MB, shallow). **`docs/PRIOR_ART.md`
is the index**: what each was read for, what was taken, and what was rejected
and why. Read it before mining any of them again — several findings already in
`AGENT_TODO.md` came from there, and re-deriving them costs more than the notes
did. They are reference material, never a dependency; nothing here imports
them.

## Things that will bite you

- **EVERY branch auto-merges, and green main auto-deploys.** `.github/workflows/automerge.yml` squash-merges **any** PR once CI is fully green — not just `agent/*` (`docs/adr/0025` widened it; the workflow's own header says so), and `.github/workflows/deploy.yml` then ships every green `main` commit to Fly (`docs/adr/0016`). **Renaming your branch protects nothing.** Exactly two things stop an auto-merge: marking the PR a **draft**, and touching a guarded path — `^docs/adr/|^.github/|^.claude/|^ARCHITECTURE.md$|^docs/STANDARDS.md$|^README.md$|^docs/AGENT_MISSION.md$|^docs/END_STATE.md$|^pyproject.toml$` (note `pyproject.toml` is on that list, so a dependency bump needs a human too). Open a draft PR whenever a human should look first. The adversarial `agent-review` job likewise runs on **every** pull request now, not only `agent/*` — except drafts, which it reviews only once they are marked ready (`docs/adr/0030`). CI's `constitution-guard` job is the belt-and-braces copy and is still `agent/*`-only — the enforcement point for every other author is automerge's own path check above. It fails any `agent/*` PR that touches `README.md`, `ARCHITECTURE.md`, `docs/STANDARDS.md`, `docs/AGENT_MISSION.md`, `docs/END_STATE.md`, this `CLAUDE.md`, or `docs/adr/` — those changes need a human-merged PR. **`.github/workflows/**` and `.claude/**` are guarded too** (`docs/adr/0022`, `docs/adr/0030`): the agent's own prompt, the auto-merge rule and the guard itself all live there, so an unreviewed edit could quietly widen everything else. The principle for the guarded set: *a file is constitutional if changing it changes what the agent is allowed to do* — which is why `AGENT_TODO.md` is deliberately not guarded. Agent PRs are authored by `claude[bot]` (the action mints a GitHub App token), **not** by `diomavro`, and nobody watches this repo — so an agent PR reaches Dio's inbox only because `daily-agent.yml` tells the agent to pass `--assignee diomavro`. Drop that flag and the whole open→merge→deploy chain goes silent.
- **A conflicted PR gets NO CI, and that looks exactly like CI being slow.**
  GitHub runs `pull_request` workflows on the merge commit, so when a branch
  conflicts with `main` it cannot build one and reports *zero* check runs —
  indistinguishable from queued, or from a dropped event. Diagnose with
  `gh api repos/diomavro/tail-lab/pulls/<n> --jq .mergeable` **before** blaming
  the scheduler (2026-09-01: 15 minutes lost to exactly that misdiagnosis). It
  matters here because agent PRs auto-merge or sit: any PR that stalls a day or
  two will conflict as siblings land, and then go quietly CI-less rather than
  red.
- **Lint limits in `pyproject.toml` are a RATCHET, not preferences**
  (`docs/adr/0023`). `max-complexity`, `max-args` and `max-statements` sit at the
  current worst offenders, each naming the function that set it. They may only
  ever go DOWN. If a change trips one, reshape the change — raising the number is
  by definition the edit that makes the codebase worse. The weekly cleanup agent
  (`weekly-cleanup.yml`) is what lowers them.
- **`agent/*` PRs get an adversarial design review in CI**, and it grades
  severity (`docs/adr/0024`): **FINDINGS** are fixed by the loop if it can and
  **merge anyway** if it cannot — a working increment never rots over a quality
  nit, and the daily agent picks the finding up later. **DEFECT** (broken build,
  weakened test, auth or data fault, constitution violation) never auto-merges
  at any number of rounds. If DEFECT stops being a small minority of blocks, the
  reviewer has drifted — tighten the prompt, do not loosen the gate. It looks only at what linters cannot see — duplication, dead
  abstraction, accretion, unearned complexity. Context for why: 40 agent PRs
  added 16,079 lines and deleted 1,020 (15.8:1) while humans on this repo ran
  2.4:1, and nothing in the gate could see it.
- **Everything automated must be logged in detail** (`docs/STANDARDS.md` §f) — ingestion runs, backtests, deploys all leave structured records; an automated behavior without runtime logging is below the bar.
- **Point-in-time correctness is the #1 invariant** (`docs/adr/0009`). Backtest reads go through the lake store's as-of resolution; tests that try to read future data must fail (see `tests/test_point_in_time_clock.py`). Bronze is immutable — re-ingesting an existing `ingest_date` is a no-op, corrections are new partitions.
- **Layering is machine-checked.** `import-linter` (contracts in `pyproject.toml`) enforces `api > research > (ingestion | transforms | feedback) > lake > contracts`, plus: `api`/`research` may never import `ingestion`. A violation fails CI.
- **Coverage floors differ by layer:** 80% overall, but **90% on `research/` and `transforms/`** — new code there needs near-complete tests, typically including a pinned synthetic case with a known analytic answer (`docs/STANDARDS.md`).
- **Tests never touch the network.** Ingestion adapters are tested against committed fixtures; live fetches happen only via the human-run `make ingest-*` targets.
- **Config lives in one place:** `src/tail_lab/config.py` (pydantic-settings, `TAIL_LAB_` prefix, `.env`). Never read `os.environ` elsewhere. `TAIL_LAB_LAKE_BACKEND=local` (default, credential-free — what CI uses, lake at `./data/`) vs `tigris` (S3 on Fly Tigris, plain `AWS_*` env names). The feedback routes 404 unless `TAIL_LAB_FEEDBACK_TOKEN` is set — that's deliberate, not a bug.
- **The daily chain sweep and the Deribit snapshot are the two jobs that must
  not miss** (`docs/adr/0020`, `docs/adr/0032`; the Deribit rules are in
  DATA_CONTRACTS §16). `.github/workflows/daily-chain-snapshot.yml`
  forward-collects the put wing from Cboe's keyless CDN every weekday at 21:30
  UTC. Every other source here except
  Deribit's books serves history on demand, so a skipped pull is a `make`
  invocation away from being fixed; nobody sells a retroactive option chain, so
  a skipped session is gone at any price. An empty sweep therefore **fails red
  on purpose** rather than no-opping, and a red build here (or in
  `daily-deribit-snapshot.yml`; see ADR 0032 §5 before trusting a late 425) is
  one that should interrupt a day. Check
  `GET /api/ingest/option-chain/status` before assuming it is healthy. Two
  gotchas: **GitHub drops scheduled runs** — the 2026-08-27 evening sweep never fired at all, and an absent run produces no red build, so a second catch-up cron at 05:00 UTC now covers it (free, because the write is idempotent); the sweep must write **one partition for all symbols** (bronze is
  immutable, so a per-symbol write persists only the first), and Cboe
  **zero-fills** `iv`/`delta`/`theo` it cannot compute — the adapter maps those to
  null, and a 0.0 in those columns is never a measurement.
  **Cboe can also freeze wholesale**: it moved `/api/global/` to
  `cdn-api.cboe.com`, and the old `cdn.cboe.com` host froze on 2026-09-23
  03:55 UTC while still answering 200 (`Last-Modified` stuck); chain paths
  began redirecting only on 09-24, index-history CSVs never did,
  every sweep read the already-captured 2026-09-22 and no-opped **green**, and
  2026-09-23 was lost. Both writers now take Nasdaq's newest completed SPY
  session as a witness and fail red when the market is ahead of Cboe. If you
  see "Cboe's feed is behind", check `curl -sIL` (follow the redirect) on
  `cdn-api.cboe.com/api/global/delayed_quotes/options/SPY.json`'s `last-modified`
  before blaming the code.
- **Surfaces are named after desk functions** (`docs/adr/0021`): Screen, Tape,
  Bake-off, Prior Art, Carry Budget, Regime, Pitch. Code layers keep their plumbing
  names; anything a human reads takes a desk word or argues for a new one in an
  ADR. "Leaderboard", "dashboard" and "panel" are not desk words.
- **A strike is picked by moneyness OR by delta, and only some routes take delta**
  (`docs/adr/0029`, `research/backtest/strike_rule.py`). Fixed moneyness
  confounds regime comparisons (`docs/PRIOR_ART.md` §1: a "10% OOM 4-week put"
  has delta 0.0006 in calm, 0.18 in crisis -- PRIOR_ART's "0.05" and "17.6"
  are desk points); `ByDelta` holds the option
  instead. Three traps: (1) the served delta is **at realised vol** — the only
  vol every past day has — so "0.10Δ" sits much closer to spot than the
  market's 10-delta put (`make delta-strike-gap` measures the gap; label it,
  never write a bare "10Δ"); (2) only `/backtest`, `/regime-verdict`,
  `/metric-screen` and `/signal-test` (Workspace, Bake-off) take a delta (the signal test defaults to 0.10Δ, `docs/adr/0033`) — the ranking, sweep,
  Surface, roll schedule, accuracy and **hypothesis memory** are moneyness-only,
  and a delta verdict has `rule_hash = None`; (3) a low-delta rule can land deeper
  than `MODEL_PRICED_MAX_MONEYNESS_PCT` (now in `put_roll.py`) when realised
  vol is high, where the premium is not a price — `beyond_model_depth_share` counts it. The
  market (quotes) path refuses a delta rule. Say which rule a result used.
- **optionsDX coverage is complete; the PRICE series is what limits you**
  (`docs/DATA_CONTRACTS.md` #12). Real 2010-2023 EOD chains in
  `data/vendor/optionsdx/` (gitignored, licence-limited, absent on CI).
  Measured 2026-09-09: **vix 168, spy 168, qqq 144, nvda 96, tsla 96 — all with
  ZERO gaps**; spx is not ingested. An earlier version of this line said "SPY
  has 63 of 168" and it was wrong: it predated the rest of the corpus arriving
  on 2026-09-03, and an adversarial reviewer built a whole finding on it.
  The real constraint is that bronze OHLCV is **Nasdaq's ~10-year
  split-adjusted history** (measured 2026-10-10: `ohlcv_spy` 2016-10-10 ..
  2026-10-08) while this panel ends 2023-12, so anything needing both has
  **1,818 overlapping trading days**. (An earlier version said "a rolling
  five-year Tiingo window, ~589 days": the source moved to Nasdaq and that
  line was never updated. Tiingo now feeds `tiingo_eod` -- dividends and
  splits -- not OHLCV.) Two joins are also
  silently wrong: the panel's `spot` is as-traded while OHLCV `close` is
  split-adjusted (**nvda differs by exactly 10**), and VIX cannot be joined at
  all because its `spot` is the index while VIX options settle on futures.
  Call `contracts/optionsdx.month_coverage` before spanning any range anyway —
  today the answer is "nothing missing", and the check is what makes that a
  finding rather than an assumption. Also: a blank
  `P_IV` means the vendor's solver failed and the REST of the greek block is
  garbage (delta pinned to -1.0, which passes the schema) — the same house rule
  as Cboe's zero-fill.
- **Position size is a placeholder, and the metrics cannot fix it.**
  `premium_budget_per_leg` is a fixed $1,000. Replacing it means maximising the
  **time-average growth of the combined portfolio** (`docs/END_STATE.md` §4 Q8),
  not ROI — and every headline metric here (`roi_on_premium`, `hit_rate`,
  `annualized`) describes a put in isolation and cannot say how much to hold.
  Standalone, the growth-optimal size for a negative-EV bet is zero; the position
  is only justifiable as a portfolio hedge. Do not report an "optimal size" for
  the put book alone.
- **The regime classifier HAS hysteresis now** — `docs/PRIOR_ART.md` §8 says it
  does not, and §8 is the historical record of what prior art suggested, not the
  current state. `contracts/regime.py` carries `HYSTERESIS_BAND = 1.0` and
  `CREDIT_HYSTERESIS_BAND = 0.5`, both wired through `classify_vix_series` and
  `classify_credit_series` as a `band` parameter, with
  `tests/test_contracts_regime_hysteresis.py` covering them. A VIX oscillating
  16.9 → 17.1 → 16.8 no longer flips regime three times.
  **What that does not fix:** `docs/adr/0015` still keys verdicts on regime, so
  the *coupling* between a noisy label and a `confirmed` verdict remains — the
  band narrows the noise, it does not remove the dependency. The moneyness
  confound above is untouched and is the live one of the pair.
- **Greeks exist now** (`option_pricer.PutGreeks`) in desk units: **vega per vol
  point, theta per calendar day**. `make greeks-check` scores them against the
  exchange's own from the chain snapshot — the only independent check that the
  *model* is right, as opposed to internally consistent. It found that every
  name was priced at `q = 0` (HYG's delta off by 0.197); since 2026-10 the
  backtest, ranking, sweep, portfolio, metric screen, roll schedule and Surface
  take the name's measured yield from
  `tiingo_eod` via `research/dividends.py` -- HYG 0.109 -> 0.023, TLT
  0.021 -> 0.012 on one session. The Book's overlay and plan
  (`hedge_overlay`, `contribution_plan`) take SPY's measured total return
  through `research/dividends.index_history`, falling back to the flat 1.9%
  `DEFAULT_DIVIDEND_YIELD` without a SPY snapshot; `model_plan`,
  `index_replication` and `skew` still use the flat yield. A continuous yield still mis-prices **annual payers** (FXI got
  worse); see `option_pricer.py` assumption 4. Without a Tiingo snapshot every
  roll says `q_source: unknown` and prices at 0 -- check that before trusting a
  price on an income name.
- **Verdict memory split on 2026-10-10 by dividend basis.** `RuleSpec` gained
  `dividends` (`contracts/hypothesis.py`), hashed only when `"measured"`: every
  older record keeps its hash, and a run where every roll had a real dividend
  basis files under a NEW hash, so ADR 0015 evidence for q-aware rules accrues
  from zero. `GET /api/putlab/memory` returns the measured record at the top
  level and the old one as `legacy` ("priced without dividends"). A run that
  priced even one roll at an unknown q = 0 still files under the old hash --
  so before the first Tiingo ingest nothing changes, and a name that only
  recently began paying (META, GOOGL) keeps filing as legacy while its window
  covers the gap between its first and second dividend. `docs/adr/0015`'s
  2026-10-10 amendment is the decision of record.
- **Deribit's crypto option books are forward-collected too, read by nothing yet** (`docs/adr/0032`): three per-book datasets, a third write route, and a quarantine kept as JSON blobs under `ops/quarantine/`, not Delta. Before touching any of it, read `docs/DATA_CONTRACTS.md` §16 -- especially its point-in-time rule and the log-fallback recovery rule.
- **Two backlogs:** the agent owns `AGENT_TODO.md`; anything needing an account/key/money goes to `HUMAN_TODO.md` and is never attempted by the agent.

## ARCHITECTURE.md's tree is partly aspirational

The layer boundaries and dependency rules in `ARCHITECTURE.md` are enforced and real. Its file tree was partly corrected against the code on 2026-12-16 (with `docs/adr/0037`), but it shows patterns, not every file, and in places it still differs from the code or shows ADR 0037's end state. As of now:

- `contracts/` is one module per dataset (`vix.py`, `ohlcv.py`, `regime.py`, `options_calendar.py`, `option_quotes.py`, `option_chain.py`, `rates.py`, `credit.py`, `cboe_strategy.py`, `hypothesis.py`, `tiingo_eod.py`, `calendar.py`, `event_calendar.py`, `kaggle_spy.py`, `mpd.py`, `optionsdx.py`, `options_expiry.py`, `sp500_constituents.py`, `vix_complex.py`, `vix_futures.py`, `deribit_options.py`).
- `ingestion/` is one module per source, named after the dataset (`ohlcv.py`, `rates.py`, `option_chain.py`, ...); the tree's `base.py`, `fred_rates.py`, `underlying_ohlcv.py` and `option_chains.py` do not exist.
- `lake/` is `store.py` (`LakeStore` protocol + `DeltaLakeStore`, including as-of resolution — there is no separate `asof.py`, though the tree, its hard rule 1 and `docs/STANDARDS.md` still name one) and `blob_store.py` (JSON blobs, used by feedback, memory and the Deribit quarantine).
- `api/` is flat (`main.py`, `deps.py`, `putlab_routes.py`, `putlab_memory_routes.py`, `feedback_routes.py`, `ingest_routes.py`, `marks_routes.py`, `deribit_routes.py`, `coverage_routes.py`, `vol_surface_routes.py`, `auth.py`, `memo.py`, `schemas.py`). The `routers/` shape in the tree is **`docs/adr/0037`'s end state**, reached in numbered batches. `deps.py` landed in batch 1, and since batch 4 every router takes its inputs from it: one cached store each (`LakeStoreDep`, `MemoryDep`, `FeedbackDep`, `QuarantineDep`), `SettingsDep` read fresh, and one clock (`NowDep`/`AsOfDep`; no route reads the wall clock itself, and the daily warm defaults to the same `get_now`). `main` imports `get_lake_store` for the lifespan warm. Every `api/` cache is a bounded `RefreshingMemo` (`api/memo.py`, `max_entries` set) that registers itself when built; tests empty them with `memo.reset_all()`, never by a cache's private name (batch 4). Token routes declare `dependencies=[RequireToken]` from `api/auth.py` (which imports `deps`, never the reverse), so a test overrides `deps.get_settings` rather than patching a module global; FastAPI runs that gate before it checks the body and query against their schema, so an unauthenticated request whose body or query fails the schema is a 404/401, not a 422 (a body that is not JSON at all is still a 422, since FastAPI parses it before any dependency runs). Batch 6 moves each route's orchestration into `research/`, one step per PR; step 1 is done, so `coverage_routes` is deps, one `research/name_coverage.compute_name_coverage` call (its result carries the snapshot ids it read and its log fields), and its log; step 2 is done, so the backtest route is deps, one `research/backtest/benchmark.compute_backtest_vs_benchmark` call (the S&P 500 hurdle and its snapshot ids, read and cited in `research/`), its `code_sha` stamp and its log, and the sweep reads the same hurdle through `benchmark.buy_and_hold`; step 3 is done, so the `roll-schedule` route is deps, the memoised ranking, one `research/backtest/roll_schedule_reads.compute_roll_schedule` call (each leg's vol and q, read and cited in `research/`) and its log, and the marked route quotes through the same call and then marks with `compute_marked_schedule` (the chain, read and cited in `research/`) instead of calling the plain route; step 4 is done, so the `surface` route is deps, its memo, one `research/surface/reads.compute_surface` call (the chain, closes and q, read and cited in `research/`, with the dividend fallback to the assumed flat yield), its `code_sha` stamp and its log, and `vol-surface`'s memoised `research/vol_surface/read.read_vol_surface` call now returns the ids it read for its log line; step 5 is done, so the Book's three routes (`hedge-overlay`, `book-plan`, `book-plan/model`) are each deps, their memo, one `research/backtest` call (`hedge_overlay.compute_hedge_overlay`, `contribution_plan.compute_book_plan`, `model_plan.compute_model_plan`, whose runs carry the Cboe, Tiingo, rates and VIX ids their reads resolved and their log fields), their `code_sha` stamps and their logs. The `book` router's fourth route, `portfolio`, is deps, one `research/backtest/portfolio.compute_portfolio` call (its run carries the VIX, price and Tiingo ids its reads returned, and its log fields) and its log, so batch 6 is complete. Until a batch lands, extend the old shape, within the limits ADR 0037 §Rollout sets for new caches and store providers.
- `frontend/src/` is `api/` (`http.ts`, the one `fetch` once batch 3 lands; `book.ts`, which holds the Portfolio's run too (ADR 0037's `book` router); `marks.ts`; `surface.ts`; `regime.ts`; and `client.ts`, every other fetcher and response type until batch 3, re-exporting the regime types until then), `shared/` (`resource.ts`, the read/action state machine, its adapters `useResource.ts`/`useAction.ts`, and the leaves several surfaces share: `chart.ts`, `ChartLabels`, `StatK`, `preregistered.ts`, `provenance.ts`, `regimeColors.ts`, `resourceState.ts`), `shell/` (the tab shell: `PutLab.tsx` hosting each visited tab under `<Activity>`, its reads in `reads.ts`, the pure `dateline.ts` and `keyedState.ts` (the Regime tab's residuals only for the rail's key), `TabNav`, `tabs.ts`, `rail.ts`, `ParamRail`, `FeedbackPanel` and its send action `feedback.ts`, `putlab.css`), `book/` (the Book, the first surface folder), `marks/` (the Marks tab and its `MarksChart`, which the Workspace's `NameCoverage` also mounts until batch 11), `regime/` (the Regime tab and `backdrop.ts`, its pure arithmetic; it has no read of its own), `pitch/` (the Pitch tab, `words.ts`, its pure formatters and sentence helpers, and `evidence.ts`, what it derives from the evidence; no read), `glossary/` (the Glossary tab and `groups.ts`, its grouping by category; no read), `portfolio/` (the Portfolio tab, its two buttons as actions in `actions.ts`, its pure logic in `basket.ts` and `EquityCurve`'s geometry in `equityCurve.ts`), `surface/` (the Surface tab, its Smile section and the resources for both reads, which the shell reads; the dateline prints the session read), `components/putlab/` (flat panels, the other tabs' views under `views/`, and `PutLab.tsx`, now only a re-export of `ResourceState` until batch 3) and `content/`, beside the Vite entry files (`main.tsx`, `App.tsx`, their CSS and `assets/`) and `architecture.test.ts`; ARCHITECTURE.md's frontend section describes it as it is. The other surface folders and one `api/` module per router are **`docs/adr/0038`'s end state**, reached in numbered batches (batches 1, 2, 4, 5, 6, 7 and 8 have landed). An e2e locator for tab content goes through `openPanel(page)` (`e2e/panel.ts`): hidden tabs stay in the page. A new read is a resource on `useResource` (a button-driven run, an action on `useAction`), in its surface's folder if that folder exists; ARCHITECTURE.md's "New Put Lab panel" row has the rest.
- `feedback/` and `memory/` are persistence layers, peers of ingestion/transforms in the import-linter contract. `memory/store.py` is `HypothesisMemory`, the verdict memory (`docs/adr/0015`).
- `transforms/` gained `dividend_yield.py` (bronze `tiingo_eod` -> the yield `q`), and `research/dividends.py` is its one reader (backtest, ranking, sweep, portfolio, metric screen, roll schedule, Surface, and the Book's overlay and plan through `index_history`; `model_plan` uses the assumed yield).
- `research/` currently has `metrics/` (downside_beta, downside_capture, tail_beta, co_skewness, co_kurtosis, vol_beta), `option_pricer.py`, `skew.py`, `accuracy.py`, `cadence.py`, `vix_stretch.py`, `data_quality.py`, `dividends.py`, `optimise.py`, `quote_coverage.py`, `name_coverage.py` (the per-name page's sessions-per-year grid), `vrp.py`, `regimes/timeline.py`, `vol_surface/` (coords, svi, read -- the implied-vol surface in log-forward moneyness, `docs/adr/0036`), `surface/` (hill, karamata, returns, paretan, ladder, implied_alpha, alpha_bound, anchors, reading, realised, smile — the Paretan tail analytics, `docs/adr/0026` — and reads, the Surface's chain, closes and dividend reads), and `backtest/` (put_roll, benchmark (the tape's S&P 500 buy-and-hold hurdle), portfolio, ranking, metric_screen, regime_verdict, walk_forward (the out-of-sample signal test, `docs/adr/0033`), signal_test, beyond_vol (frozen, `docs/adr/0035`), multiple_testing, brokerage, index_replication, index_leg (the Book's index leg, built from the Tiingo and rates reads), hedge_overlay, hedge_sizing, contribution_plan, model_plan (the Book's three reads and runs, `hedge_overlay`'s, `contribution_plan`'s and `model_plan`'s `compute_*`), sizing, sweep, growth, marks, quote_fills, quote_cache, roll_schedule, roll_schedule_reads (the roll schedule's per-leg reads and the marked schedule's chain read), strike_rule, strike_preview).

Follow the existing code's shape when extending; update `ARCHITECTURE.md` in the same change if you move it structurally, and add an ADR for consequential decisions.

## Tests mirror `src/tail_lab/` module-for-module

Flat files named `tests/test_<layer>_<module>.py` (e.g. `tests/test_research_backtest_put_roll.py`); property-based tests (hypothesis) get a `_properties` suffix. `tests/conftest.py` holds the shared fixtures.
