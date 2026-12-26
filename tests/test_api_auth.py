from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from tail_lab.api import (
    auth,
    coverage_routes,
    deps,
    deribit_routes,
    feedback_routes,
    ingest_routes,
    marks_routes,
    option_chain_nasdaq_routes,
    putlab_memory_routes,
    putlab_routes,
    vol_surface_routes,
)
from tail_lab.api.auth import RequireToken, require_bearer_token
from tail_lab.api.main import app
from tail_lab.config import Settings
from tail_lab.feedback.store import FeedbackStore
from tail_lab.lake.blob_store import BlobStore

TOKEN = "s3cret-token"


def _configured(token: str | None = TOKEN) -> Settings:
    return Settings(feedback_token=token)


# The policy, called with a Settings of the test's own. A dependency override
# would not reach these: dependency_overrides works only inside FastAPI's
# solver, and these calls do not go through it.


def test_a_correct_bearer_is_accepted() -> None:
    require_bearer_token(_configured(), f"Bearer {TOKEN}")


def test_the_scheme_is_matched_case_insensitively_but_the_token_is_not() -> None:
    """RFC 7235 makes the scheme case-insensitive; the secret is not."""
    require_bearer_token(_configured(), f"bearer {TOKEN}")
    require_bearer_token(_configured(), f"BEARER {TOKEN}")
    with pytest.raises(HTTPException) as exc:
        require_bearer_token(_configured(), f"Bearer {TOKEN.upper()}")
    assert exc.value.status_code == 401


@pytest.mark.parametrize(
    "header",
    [None, "", "Bearer", "Bearer ", "Basic " + TOKEN, TOKEN, f"Bearer {TOKEN}x", "Bearer wrong"],
)
def test_anything_that_is_not_the_token_is_401(header: str | None) -> None:
    with pytest.raises(HTTPException) as exc:
        require_bearer_token(_configured(), header)
    assert exc.value.status_code == 401


def test_an_unconfigured_deploy_returns_404_not_401() -> None:
    """Deliberate, and the reason the check comes before any header parsing:
    a deploy with no token configured does not advertise that the route exists
    at all. A 401 would confirm it does."""
    with pytest.raises(HTTPException) as exc:
        require_bearer_token(_configured(None), f"Bearer {TOKEN}")
    assert exc.value.status_code == 404


def test_the_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The token is compared with ``secrets.compare_digest``, and its answer is
    the decision: a spy that says "no" refuses even the right token. A plain
    ``==``/``!=`` would leak, through timing, how much of a guess was right."""
    seen: list[tuple[str, str]] = []

    def spy(a: str, b: str) -> bool:
        seen.append((a, b))
        return False

    monkeypatch.setattr(auth.secrets, "compare_digest", spy)
    with pytest.raises(HTTPException) as exc:
        require_bearer_token(_configured(), f"Bearer {TOKEN}")
    assert exc.value.status_code == 401
    assert seen == [(TOKEN, TOKEN)]


# ---- through the app ----------------------------------------------------------


@pytest.fixture
def feedback_client(tmp_path: Path) -> Iterator[TestClient]:
    app.dependency_overrides[deps.get_feedback_store] = lambda: FeedbackStore(BlobStore(tmp_path))
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(deps.get_feedback_store, None)


def test_the_token_is_read_fresh_on_every_request(
    feedback_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings are not captured at import or cached between requests, so
    rotating the token takes effect without a restart -- and a stale cached
    token would be a live auth bug that no other test here would catch.
    Through a real route and the real ``deps.get_settings``, with nothing
    overridden but the environment, so a cache anywhere on the path fails it."""
    monkeypatch.setenv("TAIL_LAB_FEEDBACK_TOKEN", TOKEN)
    assert feedback_client.get("/api/feedback", headers=_bearer(TOKEN)).status_code == 200
    monkeypatch.setenv("TAIL_LAB_FEEDBACK_TOKEN", "rotated")
    assert feedback_client.get("/api/feedback", headers=_bearer(TOKEN)).status_code == 401
    assert feedback_client.get("/api/feedback", headers=_bearer("rotated")).status_code == 200


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


#: Every route behind the token, and only those. A gated route that loses the
#: gate, or grows its own copy of it (three byte-equivalent copies are what
#: this module replaced), changes this set and fails the test below.
GATED = {
    ("POST", "/api/putlab/memory/record"),
    ("GET", "/api/feedback"),
    ("POST", "/api/feedback/{feedback_id}/resolve"),
    ("POST", "/api/ingest/option-chain"),
    ("POST", "/api/ingest/option-chain-calls"),
    ("POST", "/api/ingest/deribit-options/{currency}"),
    ("POST", "/api/ingest/option-chain-nasdaq/{symbol}"),
}


#: The writes that are public on purpose: the feedback window's note (``docs/
#: adr/0014``: no login exists to gate it behind) and the Book's portfolio
#: backtest, a public read that takes its legs as a JSON body. A new write route
#: must join this list or ``GATED``, which is a decision someone has to make.
PUBLIC_WRITES = {
    ("POST", "/api/feedback"),
    ("POST", "/api/putlab/portfolio"),
}

#: Every module that defines routes. The completeness check below holds this
#: list to what the app serves in its OpenAPI schema, so a new router cannot be
#: missed unless it opts out of the schema (``include_in_schema=False``).
ROUTE_MODULES = (
    coverage_routes,
    deribit_routes,
    feedback_routes,
    ingest_routes,
    marks_routes,
    option_chain_nasdaq_routes,
    putlab_memory_routes,
    putlab_routes,
    vol_surface_routes,
)


def _api_routes() -> list[APIRoute]:
    # Each module's own router, not ``app.routes``: since starlette 1.x
    # ``include_router`` leaves an opaque ``_IncludedRouter`` there.
    routes = [r for m in ROUTE_MODULES for r in m.router.routes if isinstance(r, APIRoute)]
    routes += [r for r in app.routes if isinstance(r, APIRoute)]
    return routes


def test_the_route_list_is_every_route_the_app_serves() -> None:
    served = {
        (method.upper(), path) for path, ops in app.openapi()["paths"].items() for method in ops
    }
    assert {(m, r.path) for r in _api_routes() for m in r.methods} == served


def test_every_token_route_depends_on_the_one_gate() -> None:
    assert RequireToken.dependency is require_bearer_token
    gated = {
        (method, route.path)
        for route in _api_routes()
        if any(d.call is require_bearer_token for d in route.dependant.dependencies)
        for method in route.methods
    }
    assert gated == GATED


def test_every_write_route_is_gated_or_declared_public() -> None:
    writes = {
        (method, route.path)
        for route in _api_routes()
        for method in route.methods
        if method not in {"GET", "HEAD", "OPTIONS"}
    }
    assert writes - GATED == PUBLIC_WRITES
