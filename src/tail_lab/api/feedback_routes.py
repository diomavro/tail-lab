"""HTTP routes for the in-app feedback window (``docs/adr/0014``).

Two-tier lifecycle, mirrored from ``tail_lab.feedback.store``:

- ``POST /api/feedback`` — public, unauthenticated (like the dashboard's
  read routes). Dio writes a note from the dashboard; no login exists in
  this app to gate it behind, and the write is cheap to moderate by hand
  since only Dio ever calls it in practice.
- ``GET /api/feedback`` — token-gated (Bearer), fail-closed. This is what
  the daily agent (``docs/AGENT_MISSION.md``) pulls at the start of every
  run: open ``big_picture`` directives (``standing``, never auto-resolved)
  and open ``issue``s it can act on and then resolve.
- ``POST /api/feedback/{id}/resolve`` — same token gate. The agent resolves
  an ``issue`` it fixed; the UI may also call it later so Dio can retire a
  standing directive himself (not built here — see the ADR).

The token gate is ``api/auth.py``'s ``RequireToken`` (unset token -> 404,
wrong or missing bearer -> 401, constant-time compare, read fresh on every
request, never logged).
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from tail_lab.api.auth import RequireToken
from tail_lab.api.deps import FeedbackDep
from tail_lab.api.schemas import FeedbackCreateRequest, FeedbackListResponse
from tail_lab.feedback.store import FeedbackRecord
from tail_lab.lake.blob_store import BlobNotFound

router = APIRouter()


@router.post("/api/feedback", status_code=201)
def create_feedback(body: FeedbackCreateRequest, store: FeedbackDep) -> FeedbackRecord:
    return store.add(body.text, body.kind)


@router.get("/api/feedback", dependencies=[RequireToken])
def list_feedback(store: FeedbackDep) -> FeedbackListResponse:
    open_records = store.list_open()
    return FeedbackListResponse(
        standing=[r for r in open_records if r.kind == "big_picture"],
        issues=[r for r in open_records if r.kind == "issue"],
    )


@router.post("/api/feedback/{feedback_id}/resolve", dependencies=[RequireToken])
def resolve_feedback(feedback_id: str, store: FeedbackDep) -> FeedbackRecord:
    try:
        return store.resolve(feedback_id)
    except BlobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
