# Architecture

The folder layout of this app, its medallion lakehouse, and the module
dependency rule the agent's PRs are checked against. **Do not deviate**
without updating this file (and, if the decision is significant, an ADR) in
the same change. `README.md` is the canonical specification this file
implements; if the two ever disagree, `README.md` wins and this file is
stale.

## Top-level

```
tail-lab/
├── src/tail_lab/            # Python — all backend code, one package (see below)
├── frontend/                # React + Vite + TS dashboard
├── tests/                   # pytest, mirrors src/tail_lab/ layout module-for-module
├── docs/                    # END_STATE, AGENT_MISSION, STANDARDS, DATA_CONTRACTS, adr/
├── .github/workflows/       # CI (lint/type/test/coverage/import-linter) + the daily agent cron
├── AGENT_TODO.md            # The agent's backlog (it owns this file)
├── HUMAN_TODO.md            # Dio's backlog — accounts, keys, money, deploys
├── ARCHITECTURE.md          # This file
└── README.md                # Canonical specification — read this first
```

### System context

*What talks to what, and where the human/agent sit relative to the system.*

```mermaid
flowchart LR
    subgraph Sources["Free data sources"]
        VIXSRC["CBOE VIX/SKEW complex"]
        FREDSRC["FRED — rates, credit"]
        OHLCVSRC["Underlying OHLCV"]
        EVSRC["Event calendar"]
    end

    ING["ingestion/ adapters"]
    BRZ[("bronze — immutable raw")]
    SLV[("silver — validated, typed")]
    GLD[("gold — research-ready marts")]
    RES["research/ — metrics + backtest engine"]
    API["api/ — FastAPI"]
    DASH["frontend/ — put-buying cockpit"]

    Sources --> ING --> BRZ --> SLV --> GLD --> RES --> API --> DASH

    AGENT[["Daily agent<br/>GitHub Actions cron"]]
    HUMAN(("Dio"))
    BROKER[["Brokerage<br/>outside this repo"]]

    AGENT -. "opens CI-gated PRs against<br/>ingestion/lake/transforms/research/api/frontend" .-> ING
    AGENT -. " " .-> RES
    AGENT -. " " .-> API
    AGENT -. " " .-> DASH
    HUMAN -- "reviews, merges, deploys" --> AGENT
    HUMAN -- "reads the cockpit, decides,<br/>places every trade by hand" --> DASH
    HUMAN -- "trades" --> BROKER
```

The agent never touches the `BROKER` node or anything between `DASH` and
`HUMAN`'s trading decision — see `docs/adr/0007` and `docs/AGENT_MISSION.md`.

### Deployment

```mermaid
flowchart TB
    subgraph GH["GitHub"]
        REPO["tail-lab repo"]
        CI["Actions: CI (lint/type/test/coverage)"]
        CRON["Actions: daily agent (cron + manual dispatch)"]
    end

    subgraph FLY["Fly.io"]
        APIAPP["tail-lab API app<br/>FastAPI, serves /api/* and the built SPA"]
    end

    OBJ[("Fly Tigris<br/>S3-compatible object storage<br/>bucket: tail-lab-lake")]

    REPO --> CI
    REPO --> CRON
    CRON -- "opens a code PR<br/>(data changes: immutable bronze writes,<br/>no data branch — docs/adr/0012)" --> REPO
    CI -- "gates every PR, nothing merges red" --> REPO
    REPO -- "agent PRs auto-merge on green CI;<br/>green main auto-deploys (docs/adr/0016)" --> APIAPP
    APIAPP -- "DuckDB reads/delta-rs writes Delta tables<br/>(delta ext./S3, via lake/)" --> OBJ
```

## Backend — `src/tail_lab/`

One Python package. Each subpackage is a layer with a single purpose; the
dependency direction between layers (below) is machine-checked, not just
documented.

```
src/tail_lab/
├── contracts/               # Leaf layer. pandera/pydantic schemas + shared
│   │                        # DTOs. Imports nothing else in tail_lab.
│   ├── <dataset>.py         # One module per dataset (ohlcv.py, vix.py,
│   │                        # option_chain.py, credit.py, ... — the full list
│   │                        # is in CLAUDE.md), each with its schema; see
│   │                        # docs/DATA_CONTRACTS.md.
│   ├── hypothesis.py        # RuleSpec, the key verdict memory files under.
│   └── regime.py            # Regime labels and their hysteresis bands.
│                             # Result DTOs live beside the research code that
│                             # produces them (e.g. PutBacktestResult in
│                             # research/backtest/put_roll.py); api/schemas.py
│                             # wraps them for the wire.
│
├── ingestion/                # One adapter module per external source.
│   │                         # Each adapter: fetch() -> raw frame, validates
│   │                         # against a contracts/ schema, writes bronze via
│   │                         # lake/. Adapters never read silver/gold.
│   ├── base.py               # Adapter protocol: fetch(), source_id, cadence,
│   │                         # keyless: bool.
│   ├── vix_complex.py        # CBOE VIX/VIX3M/VIX9D/VVIX/SKEW (keyless).
│   ├── fred_rates.py         # Treasury curve/SOFR/fed funds (needs FRED key
│   │                         # → HUMAN_TODO.md until the key exists).
│   ├── credit.py             # HY/IG OAS (FRED, same key).
│   ├── credit_archive.py     # One-off pinned Wayback HY OAS history
│   │                         # (1996-2025) -> bronze credit_archive (ADR 0034).
│   ├── underlying_ohlcv.py   # Broad-universe daily OHLCV.
│   ├── event_calendar.py     # Scheduled events (FOMC/CPI/earnings) +
│   │                         # manual unscheduled table.
│   └── option_chains.py      # Forward-collected chains, narrow tradable set.
│
├── lake/                     # DuckDB + Delta Lake (delta-rs) + object-storage
│   │                         # glue. The ONLY place that talks to object
│   │                         # storage (docs/adr/0012, docs/adr/0013).
│   ├── store.py              # LakeStore (the abstract interface) +
│   │                         # DeltaLakeStore — the ONE implementation
│   │                         # (as-of resolution, immutable-bronze,
│   │                         # medallion path scheme, content-hash snapshot
│   │                         # id), rooted at either a local directory
│   │                         # (default) or s3://tail-lab-lake on Fly
│   │                         # Tigris, selected via TAIL_LAB_LAKE_BACKEND
│   │                         # (tail_lab.config.get_lake_store).
│   └── asof.py               # THE as-of query primitive. Every backtest
│                              # read goes through this module — see
│                              # docs/STANDARDS.md and docs/adr/0009.
│
├── transforms/                # Pure DataFrame-in, DataFrame-out functions
│   │                          # over bronze; none touches a LakeStore.
│   ├── vix.py                 # VIX bronze->silver->gold frames, in memory.
│   ├── vix_futures.py         # Same for the VIX futures term structure.
│   ├── options_expiry.py      # Listing-cadence classification.
│   ├── dividend_yield.py      # Bronze tiingo_eod -> the dividend yield q;
│   │                          # research/dividends.py is its one reader.
│   └── marts/                 # EMPTY (only __init__.py). No gold mart exists
│                              # yet; see "The medallion lakehouse" below.
│
├── feedback/                  # Persistence peer of ingestion/transforms:
│   └── store.py               # FeedbackStore, JSON blobs via lake/blob_store.py.
├── memory/                    # Persistence peer of ingestion/transforms:
│   └── store.py               # HypothesisMemory, the verdict memory
│                              # (docs/adr/0015), JSON blobs via lake/.
│
├── research/                  # Where "which metric backtests best" gets
│   │                          # answered. The correctness-critical layer.
│   ├── metrics/                # One module per sensitivity metric.
│   │   ├── downside_beta.py
│   │   ├── co_skewness.py
│   │   └── ...
│   ├── option_pricer.py         # OptionPricer (an ABC) + BlackScholesPricer,
│   │                            # one module, not a package (docs/adr/0004).
│   ├── surface/                 # The Surface: the strike ladder and the tail
│   │   │                        # behind it (docs/adr/0021, docs/adr/0026).
│   │   ├── hill.py              # Tail index from realised moves.
│   │   ├── karamata.py          # Where a body stops and a power law starts.
│   │   ├── returns.py           # Which return basis a tail fit may use.
│   │   └── paretan.py           # Paretan relative pricing. NOT an OptionPricer.
│   └── backtest/
│       ├── put_roll.py          # The put-roll engine (run_put_roll) and its
│       │                        # as-of price loaders.
│       ├── metric_screen.py     # The Bake-off: cross-metric comparison.
│       ├── walk_forward.py      # Out-of-sample signal test: rank at t, buy at t (docs/adr/0033). Statistics + collection.
│       ├── beyond_vol.py        # Fama-MacBeth test of fragility beyond trailing vol (docs/adr/0035). FROZEN; imports walk_forward.
│       └── signal_test.py       # Top layer: walk_forward() + beyond_vol on the same periods; SignalTestResult (docs/adr/0033, 0035).
│
└── api/                       # FastAPI app. The ONLY layer the frontend talks to.
    │                          # TODAY it is flat: main.py, auth.py, memo.py,
    │                          # schemas.py, deps.py and eight *_routes.py
    │                          # modules (putlab_routes.py holds 20 of 35
    │                          # endpoints). The shape below is ADR 0037's END
    │                          # STATE, reached batch by batch: deps.py exists
    │                          # since batch 1; routers/ does not exist yet.
    ├── main.py                 # Composition root: lifespan, middleware,
    │                           # exception handlers, router includes.
    ├── deps.py                 # (ADR 0037, batches 1-4) The shared dependencies:
    │                           # one cached store each (LakeStoreDep, MemoryDep,
    │                           # FeedbackDep, QuarantineDep), SettingsDep (read
    │                           # fresh), get_now/NowDep + AsOfDep, AssetQuery,
    │                           # and the Moneyness/TenorWeeks/Years query bounds.
    │                           # Every router takes its inputs from it, and
    │                           # main uses get_lake_store for the lifespan warm.
    ├── auth.py                 # The bearer-token policy and RequireToken, a
    │                           # dependency over SettingsDep: auth imports
    │                           # deps, never the reverse.
    ├── memo.py                 # RefreshingMemo, the one cache type; every memo
    │                           # registers itself, reset_all() clears them (tests).
    ├── schemas.py              # Response models.
    ├── ingest_routes.py        # Write/admin routes: not surfaces, so they
    ├── feedback_routes.py      # stay flat. deribit_routes.py must keep its
    ├── deribit_routes.py       # module name (docs/adr/0032's no-reader rule).
    ├── option_chain_nasdaq_routes.py  # Nasdaq gap fill of the chain (adr/0039)
    └── routers/                # (ADR 0037) One APIRouter per surface, named
        ├── screen.py           # from docs/adr/0021's closed list:
        ├── bake_off.py         # screen, bake_off, tape, regime, surface,
        ├── tape.py             # marks, blotter, book, prior_art. ADR 0037
        ├── ...                 # §4 says which endpoint goes where.
        └── prior_art.py
```

### Module dependency direction — hard, machine-checked rule

```mermaid
flowchart LR
    contracts["contracts/<br/>(leaf)"]
    ingestion["ingestion/"]
    lake["lake/"]
    transforms["transforms/"]
    research["research/"]
    api["api/"]

    lake --> contracts
    ingestion --> lake
    ingestion --> contracts
    transforms --> lake
    transforms --> contracts
    research --> transforms
    research --> lake
    research --> contracts
    api --> research
    api --> transforms
    api --> lake
    api --> contracts

    api -. "no import — never fetches,<br/>only reads the lake" .-> ingestion
    research -. "no import — never fetches" .-> ingestion
    lake -. "no reverse import" .-> transforms
```

Rules, precisely. **Distinguish two different arrows:**

- **Data *flows* `sources → ingestion → lake (bronze) → transforms (silver/gold) → research → api → dashboard`.** That is the pipeline order — how bytes move.
- **Import *dependencies* point the other way — downward, toward the foundation.** The layer stack, highest to lowest, is `api > research > (ingestion, transforms, feedback, memory) > lake > contracts`. A layer may import the layers **below** it; never one above. `ingestion` and `transforms` are **peers** (neither imports the other). Concretely: `lake` imports only `contracts`; an ingestion adapter imports `lake` (to persist what it fetched) and `contracts`; `research`/`api` sit on top. Skip-level imports downward are fine (e.g. `api` reading `lake` for a pass-through endpoint).

- **`contracts/` imports nothing else in `tail_lab`.** It is the leaf every other layer depends on.
- **`lake/` is the foundation above `contracts/`.** It imports nothing internal except `contracts/`. It must never import `ingestion`, `transforms`, `research`, or `api` — the storage layer knows nothing about who fills it or reads it.
- **Two deliberate carve-outs: neither `api` nor `research` may import `ingestion`.** Fetching from external sources is a write-path concern triggered by the ingestion schedule or the agent, never by an HTTP request and never by a metric/backtest. The read/serve side depends only on data already in the lake. If an endpoint or a metric seems to need `ingestion`, that data belongs in a gold mart instead.
- **No reverse imports, ever.** Enforced by `import-linter` in CI (a `layers` contract for the stack, plus forbidden contracts — the ingestion carve-outs, the Kaggle corpus, the Deribit no-reader rule — see `pyproject.toml`). A violation fails the build; it is not a style suggestion.
- **`frontend/` talks to `api/` over HTTP only.** No frontend code imports
  Python, and no backend code imports `frontend/`.

### Where new code goes

| New thing | Goes in |
|---|---|
| New data source | `ingestion/<source>.py` (adapter) + a schema in `contracts/<dataset>.py`. If the source needs an API key or account, add the setup step to `HUMAN_TODO.md`, not code that assumes it exists. |
| New sensitivity metric | `research/metrics/<metric>.py`, registered with the backtest comparison; a test pinning a synthetic case with a known answer (`docs/STANDARDS.md`). |
| New gold mart | None exists yet, and the first one needs its own ADR (`docs/adr/0037` §Rejected). It would go in `transforms/marts/<mart>.py`, with a `contracts/` module describing its output shape. |
| New Put Lab panel | A component taking data as props, in its surface's folder under `frontend/src/` if that folder exists (`book/`, `marks/`, `surface/`, `regime/`, `pitch/`, `glossary/` and `portfolio/` so far), else in `frontend/src/components/putlab/`, styled with `.pl-*` classes in `shell/putlab.css`. Its read is a resource on `shared/useResource` (a button-driven run: an action on `shared/useAction`), defined in a `.ts` module, keyed on only its real deps; its fetcher goes over `api/http.ts` in `api/<router>.ts` once that router's module exists, else in `api/client.ts` until ADR 0038's batch 3. No new fetch effect, cache `Map` or status union is added the old way (ADR 0038 §Rollout). A spec in `frontend/e2e/`, with fixtures, whose locators for tab content go through `openPanel(page)` (`e2e/panel.ts`). |
| New option-pricing implementation | A subclass of the `OptionPricer` ABC in `research/option_pricer.py`. Never change the interface's shape without an ADR (`docs/adr/0004`). |
| New implied-vol surface analytic (forwards, smiles, no-arbitrage checks) | `research/vol_surface/` -- coordinates are log-forward moneyness `k = ln(K/F)` and total variance `w` (`docs/adr/0036`); a fit is never a certificate, so every diagnostic is evaluated on the observed range. |
| New tail/strike-ladder analytic | `research/surface/<name>.py`. This package deliberately does **not** implement `OptionPricer`: it prices relative to an anchor and has no sigma, rate or clock (`docs/adr/0026`). |
| New backtest strategy/screen | `research/backtest/` — must read exclusively through `lake/asof.py`; a test that tries to leak future data must fail (`docs/adr/0009`). |
| New API endpoint | **Today:** the area's `api/*_routes.py` module, with its inputs through `api/deps.py`: the store as `LakeStoreDep` (`deps.get_lake_store`; never a new provider, and never a fresh store per request), the as-of date as `AsOfDep`, a ticker as `AssetQuery`. Any cache is a bounded `RefreshingMemo` (`max_entries` set), never a new dict. **Once `docs/adr/0037`'s batches land:** the router for its surface under `api/routers/` (from batch 5, §4), one call into `research/`, `code_sha` stamps kept as they are, log. |
| New env var / secret | Declared once, in the backend's settings module (mirrors `paper_app`'s `Settings` pattern). Never read `os.environ` elsewhere. If it's a credential, it's a `HUMAN_TODO.md` item, not something the agent provisions. |
| New shared cross-layer type | `contracts/` — never duplicate a shape between `research` and `api`. |

## Frontend — `frontend/`

React + TypeScript (strict), talking to `api/` over HTTP only, through
`src/api/`. `api/http.ts` is the one place that calls `fetch`: its `getJson`
and `postJson` hold the ok-check and the only cast from a response body to a
type, and a non-2xx response throws `ApiError(message, status, detail)`, whose
`message` is the server's own `detail` when it sent one. The fetchers and their
response types are in one module per backend router as `docs/adr/0038` moves
them (`api/book.ts`, `api/marks.ts`, `api/surface.ts` and `api/regime.ts` so
far; `api/book.ts` holds the Portfolio's run too, which ADR 0037 puts in the
`book` router); the rest are still in `api/client.ts`, which keeps its own `fetch` calls
until ADR 0038's batch 3 moves them onto `http.ts`, and re-exports the regime
types for its remaining importers until then. The
types are mirrored by hand from the backend's pydantic response models, which
live where the backend defines them: `api/schemas.py` (6 of the 23 fetchers'
models), `research/`, `contracts/` and `feedback/`.
Nothing checks the mirror yet. There is no separate `types.ts`
(`src/components/putlab/types.ts` holds prop/control shapes, not response
shapes).

The app is the **Put Lab workspace** and nothing else. `src/shell/` is the
shell. `shell/PutLab.tsx` owns the shared controls, the active tab, the tabs
opened so far, the sheet and the layout measurement, and hosts the tabs;
`TabNav.tsx`, `tabs.ts` (the tab list and `TabId`), `rail.ts`, `ParamRail.tsx`
and `putlab.css` sit beside it. Its reads are in `shell/reads.ts`, because a
`.tsx` may import only types from `api/`: the market-wide reads (universe,
regimes, VIX stretch), the cached reads behind the Workspace and Regime tabs
and the Bake-off's headline, and the Surface tab's two reads (resources defined in `surface/resources.ts`),
the session one of which the dateline prints too. The dateline is a pure function,
`shell/dateline.ts`, with Vitest cases. The footer's feedback form is
`shell/FeedbackPanel.tsx`, its send an action on `useAction`
(`shell/feedback.ts`). Each of the nine tabs has a view: in its surface's
folder once ADR 0038 has moved it (`src/book/`'s `OverlayView` for the Book,
`src/marks/`'s `MarksView` for the Marks, `src/surface/`'s `SurfaceView` for
the Surface, `src/regime/`'s `RegimeView` for the Regime, which has no read of
its own: it shows the shell's market-wide timeline and VIX reads and its
accuracy read; `src/pitch/`'s `PitchView` for the Pitch and `src/glossary/`'s
`GlossaryView` for the Glossary, neither of which makes a read, their pure
helpers in `pitch/words.ts`, `pitch/evidence.ts` (what the Pitch derives
from its evidence) and `glossary/groups.ts`; `src/portfolio/`'s
`PortfolioView` for the Portfolio, its two buttons actions in
`portfolio/actions.ts`, its pure logic in `portfolio/basket.ts` and its
chart's geometry in `portfolio/equityCurve.ts`),
else under `components/putlab/views/`, which the shell imports under the
migration clause below (the Workspace's ranking strip
sorts by fragility or by best return, `docs/adr/0028` 2026-10-11 amendment). `ParamRail` is the *only*
control surface for the shared controls — do not add a second one (`docs/adr/
0017`). It renders only the sections the open tab reads (`rail.ts`, `docs/adr/
0028`); a tab that reads none has no rail. Two tabs make no API read: the
**Glossary** renders `src/content/concepts.ts`, and the **Pitch** renders a committed study, `src/content/pitch_evidence.json`, written
offline by `make pitch-evidence` from the lake, so its figures are bundled at
build time and change only when that file is regenerated and committed
(`docs/DATA_FLOW.md` §2). Panels not yet moved live mostly flat in
`components/putlab/`, and the views compose them. Most take data as props, but
some there (views included) still fetch their own. The leaves several surfaces
share are in `shared/` as they move: `chart.ts`, `ChartLabels`, `StatK`,
`preregistered.ts`, `provenance.ts`, `regimeColors.ts` and `resourceState.ts`
so far; `Th`, `ConceptInfo`, `signalWording`, `StandaloneNote`, `types.ts` and
`format.ts` follow in batch 3.

The shell's cached reads go through `useCachedResource` in `shell/reads.ts`:
per-resource, module-level, keyed on **only** that resource's real
dependencies, debounced, and gated off by a `null` key when the tab that needs
it is not the open one. Bronze is immutable for a given `as_of`, so a combo
seen once in a session never refetches. Keying a resource on the whole control
object instead of its real deps is the mistake to avoid — it refetches the
sweep when only the strike moved. Their state type, `ResourceState`, is in
`shared/` so a moved surface can take it as a prop; `components/putlab/PutLab.tsx`
re-exports it for the two files open PRs edit, until batch 3. The Surface
tab's two reads are on `useResource` (below), still read by the shell and gated
to the open tab; the dateline prints the Surface's session only for the key it
was read for (`sessionShown`). Through a key change a cached read holds its
previous key's state for the debounce, and `ResourceState` carries no key; so
the accuracy read, shared by the Workspace and the Regime tab, stamps its state
with its key, and the Regime tab is handed only a state made for the controls
that key holds (name, strike, tenor and years; `shell/keyedState.ts`'s
`shownFor`), else that key's cached answer, else loading. The market-wide
reads are on `useResource` (below) and are read once per page session: a failed
regimes read is an error on the Regime tab, never a "Loading" that does not
end, and the rail falls back to its built-in names while the universe is not
in.

A moved surface reads through **`shared/useResource`** (ADR 0038 Decision 2).
A resource (`defineResource` in `shared/resource.ts`, defined in the surface's
own `.ts` module, as `book/resources.ts`, `marks/resources.ts` and `surface/resources.ts` do) is a keyed read with a bounded
LRU of successful responses, kept for the page session, and an in-flight
table whose aborts are reference-counted. Each component reads through its
own handle, which debounces a key change, lets the latest key win, keeps a
`ready` state marked `stale` through the debounce, and tags every state with
the key it was made for. A 404 is `absent` and any other failure `error`,
each with the HTTP status and the server's message. `shared/useAction` is the
same for a button-driven run: a new run aborts the previous one, nothing else
does, and the run's promise resolves to the state it settled into (null if a
newer run took over), so a next step chains on it without an effect: the
Portfolio's screen starts the backtest of the basket it picked that way, and
the chain keeps going while the tab is hidden. The state machine has no React and is tested in node
(`shared/resource.test.ts`); the hooks are thin adapters, covered by e2e. Reads
not moved yet still use their old wiring: `StrikeBuild` runs its own fetch
effect, `NameSignals` and `NameCoverage` use `useRead.ts`, and the Bake-off
fetches on a button. `NameCoverage` (the Workspace's) still
mounts the Marks tab's `marks/MarksChart`, a crossing ADR 0038's batch 11
resolves; the two homes share the chart's resource, so a name read in one is
a cache hit in the other.

**Visited tabs stay mounted** (ADR 0038 Decision 4). The shell renders each
tab opened so far inside React's `<Activity>`, visible when it is the open tab
and hidden otherwise, each with its own `role="tabpanel"` (`panel-<id>`, which
`TabNav`'s `aria-controls` names), `ChunkBoundary` and `Suspense`; a tab never
opened renders nothing, so its chunk loads on first use. A hidden tab is
`display: none` and keeps its state, so the Portfolio's legs, a Bake-off run
and the Book's inputs survive a round trip. React tears down a hidden tab's
effects and re-creates them when it is shown: a `useResource` read leaves its
key (a request still in flight is aborted if it was its last reader; a
completed one is a cache hit on return), a hand-written
fetch effect refetches on return as it did on remount, and a button-driven run
keeps going (a `useAction` run is aborted only by the next run). `<Activity>`
changes what a tab keeps, not what it reads: the shell's reads are still gated
on the open tab, so a hidden tab reads nothing when a control changes
elsewhere. A view that seeds its own input from a shared control once, at
mount, takes that control as its `key` in the shell (Marks its name from the
rail's, the Portfolio its window from the years), so a control changed on
another tab re-seeds it as the old remount did, and an untouched round trip
keeps it. `ConceptInfo` portals its tooltip and dialog to its own tab panel
(the body from the rail), out of any scrolling table, so they hide with the
tab in the same commit, and closes the dialog when the tab hides. Closing alone
would not do: React runs a hidden tab's state updates at idle priority, so a
body-portaled dialog floated over the next tab for about a second. `ParamRail` still remounts
per tab (`key={tab}`).

**Where this is going: `docs/adr/0038`.** It sets the target shape (one
`fetch` in `api/http.ts`, one read hook, a folder per surface under
`frontend/src/`) and the batch order. Each surface has its own folder once its
batch lands; until then its files are under `components/putlab/`, and this
section describes them as they are.

**The import graph is enforced** by `src/architecture.test.ts` (Vitest, reading
the source with node's `fs`): a global `fetch(` call only in `api/http.ts`;
`api/` imports only `api/`; a surface folder (`screen`, `tape`, `bake-off`,
`regime`, `marks`, `surface`, `book`, `pitch`, `portfolio`, `glossary`) imports
only `api/`, `shared/` and `content/`, and only `shell/` imports a surface;
`shared/` imports no surface and not `shell/`; a `.tsx` imports only types from
`api/`, so its reads go through a resource or action in a `.ts` file. Until ADR
0038's last batch, `components/` is the unmigrated remainder: the rules do not
apply inside it, a migrated folder or a root entry file may import from it
only the shared leaves still named in the test (`format`, `Th`, `ConceptInfo`,
…), and `shell/` may also import views whose surface has not moved. Until
batch 3, `api/client.ts` is exempt from the `fetch` rule. A crossing between surfaces is resolved by moving the
shared piece to `shared/` or composing the two in `shell/`, never by an
exception in the test.

All styling is one scoped stylesheet, `shell/putlab.css`, under
`.putlab-root`. Every colour is a token defined there; nothing hard-codes a hex.
`[data-theme="plate"]` re-points the role tokens, so a component never needs a
dark-mode rule of its own.

`frontend/e2e/` is a Playwright suite that is **hermetic by default** —
Playwright starts the dev server and `e2e/fixtures/mock-api.ts` answers every
`/api/**` call from the fixtures in `e2e/fixtures/`. Assert on rendered
behaviour, not on fetch calls. `e2e/smoke-live.spec.ts` is the one spec that
talks to a real backend and skips itself unless `PLAYWRIGHT_LIVE=1`.

**A locator for tab content goes through the open tab's panel**,
`openPanel(page)` in `e2e/panel.ts` (over `page.getByRole('tabpanel')`), never
through `page` directly. Once a second tab has been opened, the first is still
in the page under a hidden `<Activity>`, and CSS, text, label and test-id
locators match its elements too (they are `display: none`, not removed), so a
`.first()` can silently pick the hidden copy; `getByRole` skips hidden
elements, so it finds only the open panel. Chrome outside the
panels (masthead, dateline, tab list, rail, footer) is still found on `page`,
and so are `ConceptInfo`'s tooltip and dialog, which are portaled into the
open panel (the body from the rail) and hide with it. The rule is not retroactive: an older assertion was rescoped where it
broke, and a new one follows the rule.

Vitest (`npm test`, `vitest.config.ts`) runs `src/**/*.test.ts` in node, with
its own `tsconfig.test.json`: pure modules, the resource state machine and the
import graph. There are no component tests in a DOM (ADR 0038 §Left alone);
rendered behaviour is the e2e suite's. CI's `e2e` job runs `npm run lint`
(oxlint, `react/exhaustive-deps` and `typescript/no-explicit-any` on) and
`npm test` ahead of the build.

## The medallion lakehouse

- **Bronze — immutable raw.** Exactly what an adapter fetched, one Delta
  table per dataset, **partitioned by `ingest_date`**. **Never overwritten,
  never edited in place** — a re-fetch or a correction is a new
  `ingest_date` partition (a new Delta commit), never a mutation; re-ingesting
  an `ingest_date` that already has a partition is a no-op. This is what
  makes point-in-time reads possible at all.
- **Silver — validated, typed.** Bronze rows pass through the
  `contracts/` schema; rows that fail are quarantined (written aside with
  the validation error attached), never silently dropped and never allowed
  to pollute silver. Silver is what `research/backtest` treats as "the
  data as it was known."
- **Gold — research-ready marts.** Derived, denormalized views built by
  `transforms/marts/` for a specific consumer: the sensitivity leaderboard,
  the OOM-put candidate list, the regime panel.
- **What runs today is bronze-only.** No silver or gold table is written:
  `transforms/marts/` is empty, and nothing outside `lake/store.py` calls its
  silver or gold methods. `research/` reads bronze as of a date, and `api/`
  computes each answer on the request, memoising the slow ones, which is why
  the API carries caches at all. Silver and gold are future work, and building them
  needs its own ADR (`docs/adr/0037` §Rejected).
- **Engine:** DuckDB, embedded, reading Delta tables directly on object
  storage via its `delta` extension (`delta_scan()`) — no separate database
  server to run or deploy, and no versioning service between the app and
  the bucket.
- **Storage format/versioning:** Delta Lake tables (delta-rs — no Spark, no
  JVM) on Fly Tigris (S3-compatible object storage, bucket `tail-lab-lake`)
  — no lakeFS, no git-style data branching. Point-in-time correctness and
  bronze immutability are implemented once, in application code
  (`DeltaLakeStore`, the same class rooted at either a local directory or
  the Tigris bucket), on top of Delta's ACID commits and native time
  travel; every result cites a content-hash **snapshot id** instead of a
  lakeFS commit or a raw Delta version. See `docs/adr/0005`, `docs/adr/0006`,
  `docs/adr/0012`, `docs/adr/0013`.

## Hard rules — do not deviate

These are the constitution from `README.md`, restated here as the rules
structural changes are checked against. Changing any requires a
human-approved ADR — the agent may propose one, never enact it
(`docs/AGENT_MISSION.md`).

1. **No look-ahead / point-in-time correctness is the #1 invariant.** A
   backtest reads data only as of its simulation clock, via
   `lake/asof.py`. Tests that try to cheat (read tomorrow's data today)
   must fail. (`docs/adr/0009`)
2. **Bronze is never overwritten.** Raw ingested data is immutable — a
   correction is a new bronze snapshot, never an edit in place
   (`docs/adr/0012`).
3. **The agent never trades and never touches money or credentials.** It
   improves the platform only. There is a permanent wall between
   research/tooling and execution. (`docs/adr/0007`)
4. **Reproducibility.** Every result carries the bronze snapshot id
   (`docs/adr/0012`) + code SHA that produced it and can be re-run
   bit-for-bit.
5. **Two backlogs, kept separate.** The agent manages `AGENT_TODO.md`.
   Anything needing an account, API key, or money goes to `HUMAN_TODO.md`
   and is never attempted by the agent. (`docs/adr/0002`)
6. **Free-data first.** The platform is built on free, ideally keyless,
   sources. Paid/account-gated upgrades are opt-in human decisions.
   (`docs/adr/0002`)
7. **Module dependency direction is machine-checked**, not just documented
   — see the diagram and `import-linter` rule above.
8. **Every change is a PR gated by CI.** Ordinary agent increments
   (`agent/*` branches) auto-merge once every CI gate is green, and green
   `main` auto-deploys to Fly via the CD workflow (`docs/adr/0016`);
   constitution changes are blocked from auto-merge by CI's
   constitution-guard and require a human-reviewed PR. The agent never
   runs a deploy itself and never holds credentials; every automated
   action leaves a detailed audit record (`docs/STANDARDS.md` §f). The
   agent may propose nothing on a given day.

## See also

- `README.md` — the canonical specification.
- `docs/END_STATE.md` — the detailed end-state this architecture builds toward.
- `docs/STANDARDS.md` — how these rules are enforced (tests, typing, CI, coverage).
- `docs/DATA_CONTRACTS.md` — the dataset schemas.
- `docs/DATA_FLOW.md` — the lineage map: which sources feed which page,
  and what breaks when one dies. This file says where code lives; that one
  says where a *number* came from.
- `docs/adr/` — the decisions behind each rule above.
