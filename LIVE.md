# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-31 05:00 ET start (pulled 2026-12-30 19:44 ET while stopped, at `9ee7938`) |
| Local deploy tag | `deploy-2026-12-31` (local commit `9ee7938`: `6eea8a0` plus 3 commits. Decisions made on or after 2027-01-01 are no longer compared with later prices by any readout or nightly record until the study is registered (study_hold.py); the decisions and prices are still saved. The text each news screen reads is saved to a private local file (agents/screen_text.py). One test fix. No prompt, gate, sizing, order or stop change.) |
| Settings at this load | No .env change, no migration. OUTCOME_HOLD_FROM "2027-01-01", SCREEN_TEXT_RECORD_ENABLED True; unchanged: TREND_BYPASS_MODE "shadow", UNIVERSE_SWEEP_ENABLED False, DEFERRED_BUY_SPACING_S 0. Full suites on `9ee7938`: 12126 passed in each mode. |
| Previous load | `deploy-2026-12-28` (`6eea8a0`), ran 2026-12-28 to 2026-12-30: trend-bypass record, scheduled watchlist pass and one-at-a-time deferred buys (both off), hash-log checker. |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
