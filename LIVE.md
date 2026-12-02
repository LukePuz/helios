# Live version

The bot runs from a local deploy branch, not from this branch. Each load is tagged locally, and the tags aren't
pushed here. So this branch can be ahead of, or differ from, the code that is running.

| | |
|---|---|
| Live since | From the 2026-12-02 05:00 ET start (pulled 2026-12-01 19:25, 19:47, 21:49 and 2026-12-02 00:49 ET while stopped) |
| Local deploy tag | `deploy-2026-12-02` (local commit `a7a755f`: `1ac1104` plus batch-1129 (`5f52ef0`) and the whole-position risk cap, switch off (`ae9640d`, review fixes `7622bb1`: resting-stop cover, setup-gates path, replay mirror; `a7a755f`: option (b) record, record version 3). batch-1129: per-source staleness in the digest's dead-source line and a batch_verify source_staleness WARN; held-override ticker tag and its registry card; story-cluster record (shadow) and its registry card; torch intra-op thread cap per Celery pool child; ollama keep-warm beat task; LLM-attention readout; brief price-source record; screener fallback word-match record (switch off); batch_verify's watch_broker_sells hour check skips NYSE holidays) |
| Settings at this load | No .env change. No migration. New constants in config.py, not read from .env: `SOURCE_HEALTH_STALE_AFTER_S = 172800` and `SOURCE_HEALTH_STALE_AFTER_S_BY_SOURCE` (report thresholds, engineering defaults: 1 day for the live VIX, options, FRED, Polygon, EDGAR and insider, 3 days for analyst ratings); `OLLAMA_KEEP_WARM_ENABLED = True`, `OLLAMA_KEEP_WARM_KEEP_ALIVE_S = 600` (ops: a beat task keeps the models loaded; beat entries 54 to 55); `TORCH_WORKER_THREADS = 2` (reliability: torch intra-op threads per pool child); `STORY_CLUSTER_SHADOW_ENABLED = True`, `STORY_CLUSTER_COSINE = 0.6`, `STORY_CLUSTER_MAX_PRIOR = 200`, `STORY_CLUSTER_EMBED_THREADS = 1` (record only); `SCREENER_FALLBACK_WORD_MATCH = False` (record, switch off). `POSITION_RISK_CAP_ENABLED = False` (sizing unchanged; each add sizing records `position_risk_cap` with what a whole-position 2% cap would allow, also on zero-share route rows). The torch cap can change MiniLM embeddings by float rounding (at most 1.7e-7). Entries, sizing, routing and analyst input unchanged; template shas unchanged. |
| Previous load | 2026-11-30 05:00 ET to 2026-12-01 19:00:14 ET (`deploy-2026-11-30`, local commit `1ac1104`; last start 2026-12-01 05:00:01) |

Commits on this branch that aren't in the deploy commit above aren't live yet (for example the held-move shadow);
they go live with a later load listed here. Updated at each deploy.
