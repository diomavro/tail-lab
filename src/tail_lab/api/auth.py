"""The single bearer-token gate for every token-protected route.

There were three of these — one each in ``feedback_routes``,
``putlab_memory_routes`` and ``ingest_routes`` — byte-for-byte equivalent
apart from a local variable name. Nothing was broken by that, and that is
rather the point: an authentication policy copied three times is one that
changes in three places, and the failure mode is silent. Tightening the
comparison, adding a second token, moving 404 to 403, or logging a refusal
would each have had to find all three, and missing one leaves a route on the
old policy with no test able to notice, because each copy is exercised only by
its own module's tests.

Found by a retrospective adversarial review on 2026-09-02, over the ~40 agent
PRs that merged before the reviewer worked (`docs/adr/0023`, `0024`).

The policy itself, unchanged from all three originals:

- **Token unset -> 404.** An unconfigured deploy does not advertise that the
  route exists at all. This is deliberate and is why the check comes before
  any parsing of the header.
- **Missing or wrong bearer -> 401.**
- **Constant-time comparison**, so a wrong token cannot be narrowed by timing.
- **The token is never logged**, and settings are read fresh per request rather
  than captured at import, so rotating it does not need a restart.

A route takes the gate as a dependency, ``dependencies=[RequireToken]``
(``docs/adr/0037``). FastAPI runs it before it checks the route's own query and
body against their schema, so an unauthenticated request whose body or query
fails the schema is refused (404 or 401), not reported (422): a route the
deploy has not configured does not reveal its fields either. A body that is not
JSON at all is the exception: FastAPI parses it before any dependency runs, so
that is a 422 whoever sends it. The settings arrive as ``SettingsDep``, which a
test overrides through ``app.dependency_overrides[deps.get_settings]``.

The import runs one way: this module imports ``api.deps`` for ``SettingsDep``,
and ``deps`` never imports this one.
"""

from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException

from tail_lab.api.deps import SettingsDep

__all__ = ["RequireToken", "require_bearer_token"]

_BEARER = "bearer "


def require_bearer_token(
    settings: SettingsDep, authorization: Annotated[str | None, Header()] = None
) -> None:
    """Raise unless ``authorization`` carries ``settings``' feedback token.

    The policy as a plain function, so a test can call it with a
    :class:`~tail_lab.config.Settings` of its own; routes reach it through
    :data:`RequireToken`.
    """
    configured = settings.feedback_token
    if not configured:
        raise HTTPException(status_code=404, detail="not found")
    presented = ""
    if authorization and authorization.lower().startswith(_BEARER):
        presented = authorization[len(_BEARER) :].strip()
    if not presented or not secrets.compare_digest(presented, configured):
        raise HTTPException(status_code=401, detail="unauthorized")


#: The gate as a route dependency: ``@router.post(..., dependencies=[RequireToken])``.
RequireToken = Depends(require_bearer_token)
