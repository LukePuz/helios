# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-08 05:00 ET start (pulled 2026-12-07 19:26 ET while stopped) |
| Local deploy tag | `deploy-2026-12-08` (local commit `289ab54`, pulled 2026-12-07 19:26 ET: `deploy-2026-12-07` (`3f100c4`) plus 27 commits. Analyst model GPU split recovery (OLLAMA_VRAM_RECOVERY_ENABLED on, floor 0.90): keep-warm stops refreshing a load below 90% in VRAM and unloads it for a GPU reload, escalating to an ollama restart if still low 15-30 min later (900 s throttle); another process or unlisted GPU memory only alerts. News poll: soft limit 840 s, a 720 s fetch deadline that dispatches what was fetched, held tickers first, then a start that rotates each 15-min pass; the cut warning names skipped tickers. Red-flag late_filing also matches the filing named without 10-Q when SEC/quarterly/annual/earnings precedes 'filing' (CLASSES_SHA 55ad8ef41c61). Daily and candidate scans run on the ingestion worker; candidate ties rank by movement score. Record only: screener dated_event provenance, keyword-fallback CPU cause (load, busiest processes), IBKR link codes per process (helios:ib_link), candidate_scan_funnel returned_tickers and tied_at_cutoff, pre_open_readiness analyst_vram_share and gpu_other_apps. Readouts: held_open_issues_readout (verdicts, screens, notices, red flags, stop exposure, legal headlines, UDR drift), scan_forward_readout.) |
| Settings at this load | No .env change. No migration. New config keys OLLAMA_VRAM_RECOVERY_ENABLED (True), OLLAMA_VRAM_SHARE_FLOOR (0.90), OLLAMA_VRAM_RECOVERY_THROTTLE_S (900). Full suites on `289ab544`: 11538 passed, 1 xfailed in each mode; template shas unchanged (prompt 20741dbf0d97 / full 9ff2d21497b2, brief a994de527dcd / 2d7efec589d0, db queries 1ce9c6ccff32, addon ea7b89255103). Fresh reviews: GPU split recovery (Fable, SAFE TO STAGE after one FIX FIRST round); red-flag late_filing (CHANGES NEEDED, then delta SAFE TO DEPLOY, then narrowed further). |
| Previous load | `deploy-2026-12-07` (`3f100c4`, pulled 2026-12-07 04:05 ET), ran 2026-12-07 05:00 to 19:00 ET: opening-minute Yahoo re-read, plan_at_fill record, gateway login pager (timer not enabled), held screen priority off. |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
