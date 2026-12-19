# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-21 05:00 ET start (pulled 2026-12-18 20:35 ET while stopped, at `ff42b2e`; test-only `96def36` on top, 20:44 ET) |
| Local deploy tag | `deploy-2026-12-21` (local commit `ff42b2e`: `deploy-2026-12-09` (`98b124cf`) plus 10 commits. FRED retry wrapped outside ingestion/macro.py (requests proxy at worker init); scan held flag; VIX fallback shadow; notice retry (switch off). XLK added to the benchmark price cache, portfolio snapshots and dashboard chart. Record only: book plans (stage book_plan) after the nightly price refresh: a 10-15 name conviction-weighted portfolio book, an industry pair long-short book and a rank long-short book, each under three scorers and two industry groupings (S&P GICS sub-industry, Yahoo industry), dollar- and beta-neutral, at the live size and at 2k/5k/25k/100k; no orders. Readout scripts/book_readout.py: account and book return series vs SPY/QQQ/XLK and a Fama-French 5-factor regression with Newey-West errors.) |
| Settings at this load | No .env change. No migration. New config key BOOK_PLAN_RECORD_ENABLED (True). Full suites on `ff42b2e`: 11878 passed, 1 xfailed in each mode; template shas unchanged (pin tests pass). |
| Previous load | `deploy-2026-12-09` (`98b124cf`, pulled 2026-12-08 19:45 ET), ran 2026-12-09 to 2026-12-18 (no broker or DB from 2026-12-16 06:32 to 12-18 19:42, network outage): red-flag late_filing wordings, ladder waits, held_own_name record. |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
