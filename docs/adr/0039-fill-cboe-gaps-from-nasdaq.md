# 39. Fill the names Cboe does not serve from Nasdaq, in datasets of their own

Date: 2026-12-26

## Status

**Accepted** on the human merge of its PR (it touches `.github/workflows/` and
`docs/adr/`). Extends `docs/adr/0020`.

## Context

The sweep quarantines a symbol whose chain is from another session. Since
2026-12-01, ANET, ARKK, ASML, CEG, VRT, VST and XBI have been missing from
every session: on 2026-12-26 Cboe's CDN was still serving their option files
with `Last-Modified` between 23 and 26 November, while their quote files were
current. Others drop out on some days. The run stayed green, because a
laggard does not count against the symbol floor.

Nasdaq's quote page API (keyless, unofficial) quoted all of them for the
current session.

## Decision

After the sweep, the workflow asks which names the newest session lacks,
fetches each from Nasdaq and posts it to the app.

- **One dataset per symbol**, `option_chain_nasdaq_<symbol>`, never unioned
  with the Cboe datasets: no implied volatility, no greeks, another venue.
- **Only the newest Cboe session, only until the next weekday's US open**, so
  live quotes are never filed under a finished session.
- **The step fails while any missing name is uncollected**, so a gap is red.

The snapshot job runs on `ubuntu-24.04`'s system Python (3.12), not
`actions/setup-python`: Nasdaq never answered the latter, on four runners,
with either User-Agent. That also restores the sweep's frozen-feed witness,
which reads Nasdaq.

## Consequences

- The runner image now decides the interpreter's patch version. A new image or
  a change at Nasdaq can block it again. The gap-fill step goes red only if
  names are missing; otherwise the sweep just warns that its frozen-feed
  witness is gone, and stays green.
- Nothing reads these datasets yet. A reader must treat them as a second
  source and say which one it used.
- Nasdaq may change or block its API at any time; the step then goes red
  daily for as long as Cboe's files stay frozen.
- Sessions lost before this shipped stay lost.
- If Cboe resumes serving a name, it stops being missing and nothing here runs
  for it.
