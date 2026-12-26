# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-28 05:00 ET start (pulled 2026-12-25 19:36 ET while stopped, at `6eea8a0`) |
| Local deploy tag | `deploy-2026-12-28` (local commit `6eea8a0`: `01aec43` plus 4 commits. Trend bypass (agents/trend_bypass.py), record only: when a trend rule stops a buy, it records whether the company's sales, estimates and headlines would have let it through; the buy is still stopped. Scheduled pass over every watchlist name before the open (tasks.universe_sweep) and one-at-a-time deferred buys: both in the code, both off. scripts/verify_commit_log.py checks the hash log of verdicts. No prompt, gate, sizing, order or stop change.) |
| Settings at this load | No .env change, no migration. TREND_BYPASS_MODE "shadow", UNIVERSE_SWEEP_ENABLED False, DEFERRED_BUY_SPACING_S 0. Full suites on `6eea8a0`: 12103 passed, 1 xfailed in each mode. |
| Previous load | `deploy-2026-12-25` (`01aec43`), ran 2026-12-25 (market closed): hash log of verdicts, borrow snapshot, dated watchlist record, input-time check, minute-price archive, append-only verdict table. |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
