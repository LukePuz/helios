# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-25 05:00 ET start (pulled 2026-12-24 19:05 and 19:24 ET while stopped, at `e48e548`) |
| Local deploy tag | `deploy-2026-12-25` (local commit `e48e548`: `96def36` plus 9 commits. Record only: the hash-commitment log of analyst verdicts is on (private store on the machine, nothing published); a nightly borrow_snapshot row with IBKR's public indicative borrow fee and shares available for the watchlist; the daily tradeable-names snapshot and non-finite price-bar line now run from the bot (09:50, retry 10:05), each in its own process. scripts/book_readout.py charges simulated shorts the recorded borrow rate, reads bars from 10 days before --since and stops at the last benchmark bar. Price cache: an empty Yahoo bar no longer replaces a stored daily price; 100 bars lost that way were refilled (scripts/repair_nonfinite_bars.py). No prompt, gate, sizing, order or stop change.) |
| Settings at this load | No .env change. No migration. New config keys BORROW_SNAPSHOT_RECORD_ENABLED, DAILY_RECORDS_ENABLED (True), DAILY_TRADEABLE_CSV, DAILY_NONFINITE_LOG; HASH_COMMIT_LOG_ENABLED is now True. Full suites on `a8cc6e9`: 11966 passed, 1 xfailed in the default mode; 11965 passed, 1 xfailed, 1 failed in shipped mode (a test comparing a clock field, fixed in `e48e548` and rerun); template shas unchanged (pin tests pass). |
| Previous load | `deploy-2026-12-21` (`ff42b2e`, test-only `96def36` on top; pulled 2026-12-18 20:35 ET), ran 2026-12-21 to 2026-12-24: XLK benchmark, record-only book plans, FRED retry, scan held flag. No broker on 2026-12-21 (login waiting for approval all session). |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
