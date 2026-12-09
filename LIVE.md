# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-09 05:00 ET start (pulled 2026-12-08 19:11 ET while stopped) |
| Local deploy tag | `deploy-2026-12-09` (local commit `5c02edb3`, pulled 2026-12-08 19:11 ET: `deploy-2026-12-08` (`092df6a`) plus 15 commits. Red-flag late_filing: company-specific plural forms ('Delayed SEC Filings', 'delays its quarterly filings'); not filing the periodic report on time ('fails to file quarterly report', 'won't file 10-Q on time', 'late with 10-Q', with negation, 'be late', 'no longer' and same-clause question guards); a headline saying the 10-Q/10-K was filed ('Files 10-Q After Delay') no longer matches when that phrase opens its own clause with a plain subject and no delay wording remains (CLASSES_SHA d7a8f630f1e5). Trade ladder (17:15) waits 10 min, up to twice, when watchlist tickers lack the session's bar, then builds anyway; the waits don't use up its two error retries. Off, not live: RED_FLAG_EDGAR_NOTICE_ENABLED (False): a held name's SEC NT 10-Q/NT 10-K would queue the red-flag late_filing review. Record only: screen provenance held_own_name_shadow (a held name's screened-out item: title names the company, material terms, new_fact); shadow registry stage held_own_name (76 stages).) |
| Settings at this load | No .env change. No migration. New config key RED_FLAG_EDGAR_NOTICE_ENABLED (False). Full suites on `5c02edb3`: 11735 passed, 1 xfailed in each mode; template shas unchanged (prompt 20741dbf0d97 / full 9ff2d21497b2, brief a994de527dcd / 2d7efec589d0, db queries 1ce9c6ccff32, addon ea7b89255103). Fresh reviews: red-flag plural (CHANGES NEEDED, then delta SAFE TO DEPLOY); not-on-time wordings (CHANGES NEEDED twice, then SAFE TO DEPLOY); filed-report guard (CHANGES NEEDED twice, then SAFE TO DEPLOY); EDGAR notice review (SAFE TO DEPLOY off; before on: retry after a no-verdict review, 48 h backfill, bought-after-notice, retry row); held_own_name (safe, record only); ladder waits (safe). |
| Previous load | `deploy-2026-12-08` (`092df6a`, pulled 2026-12-07 23:35 ET), ran 2026-12-08 05:00 to 19:00 ET: IBKR link poll, shadow IB link guard, GPU split recovery, news poll deadline and held-first order, red-flag filing without 10-Q, title_names_held. |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
