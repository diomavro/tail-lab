"""The FastAPI app: one health check, one gold-metric endpoint.

The one dashboard tile (frontend/) fetches ``GET /api/vix/stretch``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from tail_lab.api.coverage_routes import router as coverage_router
from tail_lab.api.deps import AsOfDep, LakeStoreDep, get_lake_store
from tail_lab.api.deribit_routes import router as deribit_router
from tail_lab.api.feedback_routes import router as feedback_router
from tail_lab.api.ingest_routes import router as ingest_router
from tail_lab.api.marks_routes import router as marks_router
from tail_lab.api.option_chain_nasdaq_routes import router as nasdaq_chain_router
from tail_lab.api.putlab_memory_routes import router as putlab_memory_router
from tail_lab.api.putlab_routes import router as putlab_router
from tail_lab.api.putlab_routes import warm_leaderboard_daily
from tail_lab.api.schemas import HealthResponse, VixStretchResponse
from tail_lab.api.vol_surface_routes import router as vol_surface_router
from tail_lab.config import get_settings
from tail_lab.lake.blob_store import BlobNotFound
from tail_lab.lake.store import DataNotKnown
from tail_lab.observability import configure_logging, log_event
from tail_lab.research.backtest.portfolio import InvalidPortfolio
from tail_lab.research.backtest.strike_rule import UnreachableDeltaError
from tail_lab.research.vix_stretch import compute_vix_stretch

# Composition root: configure structured logging once for the whole app
# (docs/STANDARDS.md §f) before anything starts emitting.
configure_logging()

logger = logging.getLogger("tail_lab.api.main")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Warm the opening ranking and the Workspace's bake-off line in the
    background when enabled (config ``warm_ranking``): a deploy restarts the
    process with an empty memo, and the as-of date in its key rolls over every
    UTC midnight."""
    warm = get_settings().warm_ranking
    log_event(logger, "api.startup", warm_ranking=warm)
    if warm:
        # The process's one store (api/deps.py), so the warm screen fills the
        # read cache the requests and refreshes will use.
        try:
            store = get_lake_store()
            threading.Thread(target=warm_leaderboard_daily, args=(store,), daemon=True).start()
        except (ValueError, RuntimeError):
            # A misconfigured lake (config raises ValueError) or a thread that
            # cannot start must not stop the app serving: the warm is an
            # optimisation, and the lake routes report their own failures.
            logger.exception("event=api.warm_ranking_failed")
    yield


app = FastAPI(title="tail-lab API", lifespan=lifespan)

#: The errors a route may let through as a refusal, and the status each gets
#: (``docs/adr/0037`` Decision 2). Never a bare ``LookupError`` or
#: ``ValueError``: either would turn a stray ``KeyError`` or ``ValueError``
#: anywhere in the app into a 404 or 422, when a bug must be a 500. Until batch
#: 7 removes the routes' own ``except LookupError``/``except ValueError``
#: translators, those still answer first, with the same status and body.
REFUSALS: dict[type[Exception], int] = {
    DataNotKnown: 404,
    BlobNotFound: 404,
    UnreachableDeltaError: 422,
    InvalidPortfolio: 422,
}


def _refusal(status: int) -> Callable[[Request, Exception], Awaitable[Response]]:
    """A handler answering ``status`` with the body a route's
    ``HTTPException(status, detail=str(exc))`` sends: ``{"detail": str(exc)}``."""

    async def refuse(_: Request, exc: Exception) -> Response:
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    return refuse


def add_error_handlers(target: FastAPI) -> None:
    """Register one handler per :data:`REFUSALS` entry on ``target``."""
    for exc_type, status in REFUSALS.items():
        target.add_exception_handler(exc_type, _refusal(status))


add_error_handlers(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # POST for the feedback window's public write endpoint
    # (api/feedback_routes.py); everything else the dashboard calls is GET.
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# Backtest and vol-surface JSON run 100-200 kB and the SPA bundle 300 kB; Fly's
# proxy does not compress, so without this every byte crosses the wire raw.
app.add_middleware(GZipMiddleware, minimum_size=1000)

app.include_router(feedback_router)
app.include_router(putlab_memory_router)
app.include_router(putlab_router)
app.include_router(ingest_router)
app.include_router(marks_router)
app.include_router(coverage_router)
app.include_router(deribit_router)
app.include_router(nasdaq_chain_router)
app.include_router(vol_surface_router)


def cache_control_for(path: str, status: int, content_type: str) -> str | None:
    """Vite content-hashes every file under ``/assets/``, so a 200 there never
    changes and a browser may keep it for good; a new deploy changes the name.
    HTML must revalidate every time: a heuristically cached index.html asks
    for chunk names the last deploy deleted."""
    if status == 200 and path.startswith("/assets/"):
        return "public, max-age=31536000, immutable"
    if content_type.startswith("text/html"):
        return "no-cache"
    return None


@app.middleware("http")
async def security_headers(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Defense-in-depth response headers on every response (API + SPA)."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    cache = cache_control_for(
        request.url.path, response.status_code, response.headers.get("content-type", "")
    )
    if cache is not None:
        response.headers["Cache-Control"] = cache
    return response


@app.get("/api/health")
def health() -> HealthResponse:
    return HealthResponse(status="ok")


@app.get("/api/vix/stretch")
def vix_stretch(resolved_as_of: AsOfDep, store: LakeStoreDep) -> VixStretchResponse:
    try:
        result = compute_vix_stretch(store, as_of=resolved_as_of)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return VixStretchResponse(**result.model_dump())


# Serve the built React SPA directly (single-container Fly deploy, matching
# the sibling tip_app pattern) when frontend/dist exists. Absent in tests
# and local `make api` runs against an unbuilt frontend — routes above are
# registered first so /api/* always takes precedence.
_dist_dir = get_settings().static_dir or (Path(__file__).resolve().parents[3] / "frontend" / "dist")
if _dist_dir.is_dir():
    app.mount("/", StaticFiles(directory=_dist_dir, html=True), name="spa")
