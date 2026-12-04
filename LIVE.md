# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-04 05:00 ET start (pulled 2026-12-03 19:10 and 19:33 ET while stopped) |
| Local deploy tag | `deploy-2026-12-04` (local commit `d292fce`: `fca7bb1` plus batch-1203, eight commits: profit-target breakeven move regular-hours guard behind `BREAKEVEN_RTH_ONLY` (off: proceeds and logs a would-defer line); Google News HTTP 429 tickers logged each poll, retry behind `NEWS_429_RETRY_ENABLED` (off: logs would-retry); material_event guidance-change term (record only); wider-tone record words for hearing and insider-sale titles (record only); market-closed deferral alert and log line name the path at the open (drift-check retry, or expired and re-analysed past the 16 h age limit), logged at WARNING, with neutral wording when the path cannot be told) |
| Settings at this load | No .env change. No migration. Both new switches shipped off: `BREAKEVEN_RTH_ONLY`, `NEWS_429_RETRY_ENABLED`. Fresh reviews of the two order/stop-path changes (breakeven guard; deferral wording): APPROVE, no must-fix. Full suites on `d292fce`: 10612 passed, 1 xfailed in each mode. Entries, sizing, routing and analyst input unchanged; template shas unchanged. |
| Previous load | 2026-12-03 05:00 ET to 2026-12-03 19:00 ET (`deploy-2026-12-03`, local commit `fca7bb1`: batch-1202 plus the reviewed 1130-1136 stack; start 2026-12-03 05:00:13) |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
