# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-07 05:00 ET start (pulled 2026-12-04 19:10 ET and again 19:53 ET while stopped) |
| Local deploy tag | `deploy-2026-12-05` (local commit `447af84`: `d292fce` plus batch-1204, the late-filing pair, and sell routing (three commits). Sell routing, approved by Luke via Jarvis (bus #516): the analyst prompt lets a TRIM/EXIT at conviction 5+ carry pass_to_risk (prompt shas move); `TRIM_EXIT_LIVE` defaults on (rule-routed sales in earnings_pre); a red-flag held review (late filing, internal controls, restatement, auditor change) queued once per class per session on the held LLM queue, held to the open off-hours; a guard on sales by the model's own flag (no second sale while one is pending, no TRIM within `TRIM_EXIT_COOLDOWN_DAYS` of a SELL). The batch-1204 commits are all record-only or switched off: Google News 429 retry stats booked under google_news_retry; wider-tone record insider-sale regex with a planned-sale label and insider_subject_match; tighten-sizing record print_window; macro print outcome record (headline FRED series on jobs/CPI days, released flag, Redis completion gate, 08:35/08:50 runs and a 09:20 rerun only if incomplete); macro print reaction record (SPY/QQQ/TLT and held names after jobs/CPI at 08:50 and FOMC at 15:35, windows +5/+15 and +45/+90 for FOMC); held_run_record (5- and 10-session cumulative moves for held names); pending_entry_news record on deferred-entry retries; material_event late-filing term; EDGAR NT 10-Q / NT 10-K notices recorded to activity_feed as late_filing_notice with a held flag, not routed) |
| Settings at this load | No .env change (TRIM_EXIT_ENABLED already true there; TRIM_EXIT_LIVE and RED_FLAG_REVIEW_ENABLED not set, so their new defaults apply: on). No migration. 59 beat entries (four new macro-print entries); new task tasks.review_red_flag_hit. Fresh review of the sell routing: REQUEST CHANGES, fixed, delta review APPROVE. Full suites on `447af84`: 10739 passed, 1 xfailed in each mode. Template shas: prompt_template_sha 6b93fe2037b7 -> 20741dbf0d97, prompt_template_full_sha c553694b23b4 -> 9ff2d21497b2; the other four unchanged. Entries, sizing and buy routing unchanged. |
| Previous load | 2026-12-04 05:00 ET to 2026-12-04 19:00 ET (`deploy-2026-12-04`, local commit `d292fce`) |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
