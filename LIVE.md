# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-03 05:00 ET start (pulled 2026-12-02 19:09 ET while stopped) |
| Local deploy tag | `deploy-2026-12-03` (local commit `bae2380`: `a7a755f` plus batch-1202, seven record- or log-only cherry-picks: option-contract quote page count on every news poll, with the filter switch off; a log-only count of Google items past the per-feed cap with a pubDate in the age window; one log line with each post-refresh price-history hook's result; `entry_plan_available` booleans on the held brief's entry-conviction record; `elapsed_ms` and `torch_threads` on the story-cluster record; a WARNING when the earnings calendar's replace_future removes a date within 3 days, with held) |
| Settings at this load | No .env change. No migration. New constants, not read from .env: `NEWS_OPTION_PAGE_FILTER_ENABLED = False` (count only; switching it on changes which items enter the news stream, Luke's), `db.IMMINENT_EARNINGS_DAYS = 3` (log only). Everything from the previous load carries over unchanged, including `POSITION_RISK_CAP_ENABLED = False`. Entries, sizing, routing and analyst input unchanged; template shas unchanged. |
| Previous load | 2026-12-02 05:00 ET to 2026-12-02 19:00 ET (`deploy-2026-12-02`, local commit `a7a755f`: batch-1129 and the whole-position risk cap, switch off; start 2026-12-02 05:00:15) |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
