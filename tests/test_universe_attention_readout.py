"""scripts/universe_attention_readout.py: per-name attention and candidate
recurrence (limitations audit 2026-12-06 09:23 #4)."""
import importlib.util
import inspect
import os
from datetime import date

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "universe_attention_readout.py")
_spec = importlib.util.spec_from_file_location("universe_attention_readout", _P)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

MD = """# Watchlist
| Ticker | Company | Role | Tier |
|---|---|---|---|
| NVDA | Nvidia | Compounder | Core |
| INTC | Intel | Watch | Watch |
| BRK-B | Berkshire | Compounder | Core |
| NVDA | dup | x | y |
text | NOT | a row
"""


def test_watchlist_tickers_keeps_unparsed_rows_and_skips_header():
    assert M.watchlist_tickers(MD) == ["NVDA", "INTC", "BRK-B"]


def test_build_counts_off_list_and_candidates():
    counts = {"screens": {"NVDA": 10, "AMD": 3}, "relevant": {"NVDA": 4},
              "verdicts": {"NVDA": 6, "AMD": 2}, "routed": {"NVDA": 1}}
    cands = [("TGT", date(2026, 11, 9)), ("TGT", date(2026, 11, 16)), ("INTC", date(2026, 11, 16)),
             ("TGT", date(2026, 11, 16))]
    r = M.build(["NVDA", "INTC"], counts, cands)
    assert r["names"]["NVDA"] == {"screens": 10, "relevant": 4, "verdicts": 6, "routed": 1}
    assert r["names"]["INTC"] == {"screens": 0, "relevant": 0, "verdicts": 0, "routed": 0}
    assert list(r["off_list"]) == ["AMD"]
    assert r["n_scans"] == 2
    assert r["candidates"][0] == {"ticker": "TGT", "scans": 2, "last": "2026-11-16", "on_watchlist": False}
    assert r["candidates"][1]["on_watchlist"] is True
    assert r["summary"] == {"watchlist": 2, "no_screen": 1, "no_verdict": 1, "verdicts": 6,
                            "top_share": 1.0}
    txt = M.render(r, 8, "live")
    assert "no verdict 1" in txt and "AMD (3/0/2/0)" in txt and "TGT 2/2" in txt and "INTC 1/2 (on list)" in txt


def test_empty_and_capped():
    r = M.build([], {}, [])
    assert r["summary"]["top_share"] is None and "(no candidates)" in M.render(r, 8, "live")
    cands = [(f"T{i}", date(2026, 11, 9)) for i in range(M.CANDIDATES_SHOWN + 5)]
    txt = M.render(M.build(["NVDA"], {}, cands), 8, "live")
    assert "... and 5 more, each returned in 1 scans or fewer" in txt


def test_coverage_line_only_while_the_window_predates_screen_rows():
    from datetime import datetime, timezone
    r = M.build(["NVDA"], {}, [])
    assert "Coverage:" in M.render(r, 8, "live", now=datetime(2026, 12, 6, tzinfo=timezone.utc))
    assert "Coverage:" not in M.render(r, 8, "live", now=datetime(2027, 1, 5, tzinfo=timezone.utc))


def test_reads_only():
    src = inspect.getsource(M)
    for word in ("INSERT", "UPDATE ", "DELETE FROM", "commit("):
        assert word not in src, word
    fetch = inspect.getsource(M._fetch)
    assert "SET TRANSACTION READ ONLY" in fetch and "rollback()" in fetch


def test_main_refuses_without_the_pooler_port(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert M.main([]) == 2 and "6543" in capsys.readouterr().err
