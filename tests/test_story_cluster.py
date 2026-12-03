"""Story-cluster shadow (agents/story_dedup.py story_cluster, roadmap 04e9):
record only, on the event verdict's provenance.trigger.story_dedup. A
cluster id, its size so far and first_seen per event analysis; the readout
reports verdicts per cluster and how their actions split, with no
thresholds."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from agents import story_dedup as sd

_REAL_EMBED = sd._embed_titles     # captured at import, before the conftest stub
NOW = datetime(2026, 11, 24, 13, 30, tzinfo=timezone.utc)

# A fake embedder: each text's vector is fixed by its first word, so the
# cosine between two titles is set by the test (unit vectors in 3-d).
_VEC = {"huang": [1.0, 0.0, 0.0], "ceo": [0.8, 0.6, 0.0], "sec": [0.0, 1.0, 0.0],
        "fund": [0.0, 0.0, 1.0]}


def _embed(texts):
    return [_VEC[t.split()[0]] for t in texts]


class _Counting:
    def __init__(self):
        self.texts = []

    def __call__(self, texts):
        self.texts.extend(texts)
        return _embed(texts)


def _p(sid, hours_ago, title, action="HOLD", cluster=None, url=None):
    return {"signal_id": sid, "timestamp": NOW - timedelta(hours=hours_ago), "title": title,
            "url": url, "source": "news", "model_action": action, "story_cluster": cluster}


def _sc(trigger_title, prior, threshold=0.6, dup=None, embed=_embed, **kw):
    return sd.story_cluster("NVDA", {"title": trigger_title}, prior, NOW, 24.0, threshold,
                            dup, embed=embed, **kw)


# ── the pure record ─────────────────────────────────────────────────────────

def test_a_first_item_starts_a_cluster():
    rec = _sc("huang returns", [])
    assert rec["embed"] == "no_prior_title"
    assert rec["cluster_size_so_far"] == 1
    assert rec["cluster_id"].startswith("NVDA:20261124T133000Z:")
    assert rec["first_seen"] == NOW.isoformat(timespec="seconds")
    assert rec["link"] is None
    assert rec["cluster_actions_so_far"] == {}


def test_it_joins_the_most_similar_earlier_verdicts_cluster_and_inherits_first_seen():
    cl = {"cluster_id": "NVDA:20261124T103418Z:f905a9", "first_seen": "2026-11-24T10:34:18+00:00"}
    prior = [_p(3, 0.5, "ceo reinstated", "ADD", cl), _p(2, 1.0, "huang back", "HOLD", cl),
             _p(1, 2.0, "sec probe", "HOLD", None)]
    rec = _sc("huang returns", prior)
    assert rec["link"] == "cosine"
    assert rec["best_cosine"] == 1.0
    assert rec["best_cosine_signal_id"] == 2
    assert rec["linked_signal_id"] == 2
    assert rec["cluster_id"] == cl["cluster_id"]
    assert rec["first_seen"] == cl["first_seen"]
    assert rec["cluster_size_so_far"] == 3
    assert rec["cluster_actions_so_far"] == {"ADD": 1, "HOLD": 1}
    assert rec["compared"] == 3
    assert rec["embed"] == "ok"


def test_below_the_cosine_it_starts_a_new_cluster_and_keeps_the_score():
    rec = _sc("huang returns", [_p(1, 1.0, "ceo reinstated")], threshold=0.9)
    assert rec["best_cosine"] == 0.8
    assert rec["link"] is None
    assert rec["cluster_size_so_far"] == 1
    assert rec["cluster_id"].startswith("NVDA:20261124T133000Z:")


def test_a_repeat_of_the_same_url_joins_even_when_the_title_differs():
    prior = [_p(5, 1.0, "fund collapses", cluster={"cluster_id": "NVDA:c1", "first_seen": "t0"})]
    rec = _sc("huang returns", prior, dup={"signal_id": 5, "match": "url"})
    assert rec["best_cosine"] == 0.0
    assert rec["link"] == "url"
    assert rec["cluster_id"] == "NVDA:c1"
    assert rec["first_seen"] == "t0"
    assert rec["cluster_size_so_far"] == 2


def test_an_earlier_verdict_from_before_the_record_is_its_own_cluster():
    rec = _sc("huang returns", [_p(77, 1.5, "huang back", "ADD")])
    assert rec["cluster_id"] == "NVDA:sig77"
    assert rec["first_seen"] == (NOW - timedelta(hours=1.5)).isoformat(timespec="seconds")
    assert rec["cluster_size_so_far"] == 2
    assert rec["cluster_actions_so_far"] == {"ADD": 1}


def test_verdicts_outside_the_window_or_not_earlier_are_ignored():
    prior = [_p(1, 30.0, "huang back"), _p(2, -0.5, "huang back"), _p(3, 0.0, "huang back")]
    rec = _sc("huang returns", prior)
    assert rec["embed"] == "no_prior_title"
    assert rec["compared"] == 0
    assert rec["cluster_size_so_far"] == 1


def test_a_failed_embedding_links_by_repeat_only_and_says_so():
    def boom(texts):
        raise RuntimeError("no model")
    prior = [_p(5, 1.0, "huang back", cluster={"cluster_id": "NVDA:c1", "first_seen": "t0"}),
             _p(6, 2.0, "huang again")]
    rec = _sc("huang returns", prior, embed=boom)
    assert rec["embed"] == "unavailable"
    assert rec["embed_error"] == "RuntimeError"
    assert rec["link"] is None
    assert rec["best_cosine"] is None
    rec = _sc("huang returns", prior, embed=boom, dup={"signal_id": 5, "match": "story_key"})
    assert rec["link"] == "story_key"
    assert rec["cluster_id"] == "NVDA:c1"


def test_earlier_titles_are_embedded_once_per_process():
    cache, emb = {}, _Counting()
    prior = [_p(1, 1.0, "huang back"), _p(2, 2.0, "sec probe")]
    _sc("huang returns", prior, embed=emb, cache=cache)
    _sc("ceo reinstated", prior, embed=emb, cache=cache)
    assert emb.texts == ["huang returns", "huang back", "sec probe", "ceo reinstated"]
    assert set(cache) == {1, 2}


def test_at_most_max_prior_titles_are_compared():
    prior = [_p(i, i * 0.1, "sec probe") for i in range(1, 6)]
    rec = _sc("huang returns", prior, max_prior=2)
    assert rec["capped"] is True
    assert rec["compared"] == 2


def test_no_title_still_gets_a_cluster():
    rec = sd.story_cluster("NVDA", {"title": None}, [_p(1, 1.0, "huang back")], NOW, 24.0, 0.6,
                           None, embed=_embed)
    assert rec["embed"] == "no_title"
    assert rec["cluster_id"].endswith(":notitle")
    assert rec["cluster_size_so_far"] == 1


def test_the_text_embedded_drops_the_google_news_publisher():
    assert sd.cluster_title("Nvidia reinstates Huang - Reuters",
                            "https://news.google.com/rss/articles/x") == "nvidia reinstates huang"
    assert sd.cluster_title(None) == ""


# ── on the story_dedup record ───────────────────────────────────────────────

@pytest.fixture
def on(monkeypatch):
    import config
    monkeypatch.setattr(config, "STORY_DEDUP_SHADOW_ENABLED", True)
    monkeypatch.setattr(config, "STORY_CLUSTER_SHADOW_ENABLED", True)
    monkeypatch.setattr(config, "STORY_CLUSTER_COSINE", 0.6)
    monkeypatch.setattr(sd, "_embed_titles", _embed)


def _live_prior():
    return [{"signal_id": 9, "timestamp": datetime.now(timezone.utc) - timedelta(hours=1),
             "title": "huang back", "url": None, "source": "news", "model_action": "HOLD",
             "story_cluster": {"cluster_id": "NVDA:c9", "first_seen": "t9"}}]


def test_the_record_carries_story_cluster_and_keeps_its_version(on):
    with patch("db.recent_event_verdicts", return_value=_live_prior()):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert rec["version"] == sd.STORY_DEDUP_VERSION
    sc = rec["story_cluster"]
    assert sc["cluster_id"] == "NVDA:c9"
    assert sc["cluster_size_so_far"] == 2
    assert sc["version"] == sd.STORY_CLUSTER_VERSION
    assert rec["would_skip_duplicate"] is False      # story_dedup's own labels unchanged


def test_switch_off_no_key(on, monkeypatch):
    import config
    monkeypatch.setattr(config, "STORY_CLUSTER_SHADOW_ENABLED", False)
    with patch("db.recent_event_verdicts", return_value=_live_prior()):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert "story_cluster" not in rec


def test_a_failed_read_records_no_cluster(on):
    with patch("db.recent_event_verdicts", side_effect=RuntimeError("db down")):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert rec["story_cluster"]["cluster_id"] is None
    assert rec["story_cluster"]["read"] == "error: RuntimeError"


def test_the_conftest_stub_never_loads_the_model_and_the_record_survives():
    """Without a test's own embed the conftest stub raises; the record says
    so and still carries a cluster."""
    import config
    with patch.object(config, "STORY_DEDUP_SHADOW_ENABLED", True), \
         patch.object(config, "STORY_CLUSTER_SHADOW_ENABLED", True), \
         patch("db.recent_event_verdicts", return_value=_live_prior()):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert rec["story_cluster"]["embed"] == "unavailable"
    assert rec["story_cluster"]["embed_error"] == "RuntimeError"
    assert rec["story_cluster"]["cluster_size_so_far"] == 1


def test_an_unexpected_failure_still_returns_the_record(on, monkeypatch):
    monkeypatch.setattr(sd, "story_cluster", lambda *a, **k: 1 / 0)
    with patch("db.recent_event_verdicts", return_value=_live_prior()):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert rec["story_cluster"]["error"] == "ZeroDivisionError"
    assert rec["read"] == "ok"


def test_the_embedder_is_vector_stores_cpu_one(monkeypatch):
    """_embed_titles calls vector_store.embed_many (the CPU MiniLM, no
    .chromadb client)."""
    import vector_store
    seen = []
    monkeypatch.setattr(vector_store, "embed_many", lambda texts: seen.append(texts) or [[1.0]])
    monkeypatch.setattr(vector_store, "_get_client", lambda: 1 / 0)
    assert _REAL_EMBED(["a"]) == [[1.0]]
    assert seen == [["a"]]


def test_the_embedding_runs_on_one_torch_thread_and_restores_it(monkeypatch):
    import torch
    import vector_store
    seen = []
    monkeypatch.setattr(vector_store, "embed_many",
                        lambda texts: seen.append(torch.get_num_threads()) or [[1.0]])
    before = torch.get_num_threads()
    _REAL_EMBED(["a"])
    assert seen == [1]
    assert torch.get_num_threads() == before

    def boom(texts):
        raise RuntimeError("x")
    monkeypatch.setattr(vector_store, "embed_many", boom)
    with pytest.raises(RuntimeError):
        _REAL_EMBED(["a"])
    assert torch.get_num_threads() == before          # restored on failure too


# ── readout ─────────────────────────────────────────────────────────────────

def _ro():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "scripts", "story_cluster_readout.py")
    spec = importlib.util.spec_from_file_location("story_cluster_readout", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _row(sid, minutes, action, cid=None, title="huang back", ticker="NVDA"):
    return {"signal_id": sid, "ticker": ticker, "timestamp": NOW + timedelta(minutes=minutes),
            "action": action, "title": title, "url": None, "source": "news", "cluster_id": cid}


def test_summary_counts_shares_and_both():
    ro = _ro()
    g = ro.summarise([_row(1, 0, "HOLD", "c1"), _row(2, 5, "ADD", "c1"), _row(3, 9, "WATCH", "c1"),
                      _row(4, 3, "HOLD", "c2"), _row(5, 4, "HOLD", None)])
    by = {x["cluster_id"]: x for x in g}
    assert by["c1"]["verdicts"] == 3
    assert by["c1"]["actions"] == {"ADD": 1, "HOLD": 1, "WATCH": 1}
    assert by["c1"]["n_buy"] == 1
    assert by["c1"]["n_hold"] == 2
    assert by["c1"]["both"] is True
    assert by["c2"]["both"] is False
    assert by["unrecorded"]["verdicts"] == 1
    assert by["c1"]["first"] == "08:30"
    assert by["c1"]["last"] == "08:39"


def test_render_is_facts_only():
    ro = _ro()
    text = ro.render(ro.summarise([_row(1, 0, "HOLD", "c1"), _row(2, 5, "ADD", "c1"),
                                   _row(3, 1, "OPEN", "c2")]), "Recorded", 2)
    assert "With 2+ verdicts: 1 (2 verdicts)" in text
    assert "both an OPEN/ADD and a HOLD/WATCH: 1 (2 verdicts)" in text
    assert "| NVDA | 2026-11-24 | c1 | 2 | 08:30-08:35 | ADD 1, HOLD 1 | 50% | 50% | 0% | yes |" in text
    assert "c2" not in text                       # one verdict: below --min-size
    assert "huang" not in text                    # titles not printed
    assert "$" not in text


def test_recluster_uses_the_live_rule_offline():
    ro = _ro()
    rows = [_row(1, 0, "HOLD", title="huang back"), _row(2, 10, "ADD", title="ceo reinstated"),
            _row(3, 20, "HOLD", title="sec probe"), _row(4, 30, "ADD", title="huang again")]
    at_07 = {r["signal_id"]: r["cluster_id"] for r in ro.recluster(rows, 0.7, 24.0, _embed)}
    assert at_07[1] == at_07[2] == at_07[4]
    assert at_07[3] != at_07[1]
    at_09 = {r["signal_id"]: r["cluster_id"] for r in ro.recluster(rows, 0.9, 24.0, _embed)}
    assert at_09[2] != at_09[1]
    assert at_09[4] == at_09[1]


def test_main_reads_the_span_and_prints(monkeypatch, capsys):
    ro = _ro()
    seen = {}

    def fetch(since, until, env, ticker, lookback_hours=0.0):
        seen.update(since=since, until=until, env=env, ticker=ticker, lookback=lookback_hours)
        return [_row(1, 0, "HOLD", "c1"), _row(2, 5, "ADD", "c1")]
    monkeypatch.setattr(ro, "_fetch", fetch)
    assert ro.main(["--since", "2026-11-24", "--until", "2026-11-25", "--ticker", "nvda"]) == 0
    out = capsys.readouterr().out
    assert seen["ticker"] == "NVDA"
    assert seen["lookback"] == 0.0
    assert "Event verdicts: 2." in out
    assert "| NVDA | 2026-11-24 | c1 | 2 |" in out


def test_main_with_cosine_reads_the_window_before_and_shows_only_the_span(monkeypatch, capsys):
    ro = _ro()
    monkeypatch.setattr(sd, "_embed_titles", _embed)
    seen = {}

    def fetch(since, until, env, ticker, lookback_hours=0.0):
        seen["lookback"] = lookback_hours
        early = _row(9, -24 * 60 + 30, "ADD", title="huang first")   # the day before, in the window
        early["timestamp"] = datetime(2026, 11, 23, 20, 0, tzinfo=timezone.utc)
        return [early, _row(1, 0, "HOLD", title="huang back"), _row(2, 5, "HOLD", title="huang again")]
    monkeypatch.setattr(ro, "_fetch", fetch)
    assert ro.main(["--since", "2026-11-24", "--until", "2026-11-25", "--cosine", "0.6"]) == 0
    out = capsys.readouterr().out
    assert seen["lookback"] == 24.0
    assert "Event verdicts: 2." in out
    table = out.split("## Re-clustered")[1]
    assert "| HOLD 2 |" in table                  # the earlier ADD joined the cluster but isn't shown
    assert "| NVDA:20261123T200000Z:" in table   # the cluster the day before started
    assert "ADD 1" not in table


# ── the prompt and the brief are unchanged (real analyze, model call stubbed) ─

_PUBLISHED = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()   # one value for both runs


def _through_real_analyze(monkeypatch, cluster_on: bool):
    """crew.deep_analyze -> the real analyst.analyze with the story-dedup
    shadow on and the cluster record on or off; the earlier verdicts carry a
    story_cluster, as db.recent_event_verdicts now returns them. Returns the
    prompt sent to the model, the brief builder's call args and the trigger
    logged on the verdict row."""
    import json
    from unittest.mock import MagicMock
    import config
    from agents import crew
    monkeypatch.setattr(config, "STORY_DEDUP_SHADOW_ENABLED", True)
    monkeypatch.setattr(config, "STORY_CLUSTER_SHADOW_ENABLED", cluster_on)
    monkeypatch.setattr(sd, "_embed_titles", _embed)
    event = {"ticker": "NVDA", "source": "news", "title": "Huang returns as CEO - CNBC",
             "url": "https://news.google.com/rss/articles/B?oc=5", "text": "x",
             "published_at": _PUBLISHED}
    prior = [{"signal_id": 5, "timestamp": datetime.now(timezone.utc) - timedelta(minutes=30),
              "title": "huang back at Nvidia", "url": "https://x.example/a", "source": "news",
              "model_action": "HOLD",
              "story_cluster": {"cluster_id": "NVDA:20261124T103418Z:f905a9",
                                "first_seen": "2026-11-24T10:34:18+00:00"}}]
    sent = []
    reply = json.dumps({"action": "WATCH", "conviction": 4, "reasoning": "r", "sources": []})
    with patch("ibkr.IBKRClient", return_value=MagicMock()), \
         patch("context_engine.assemble_brief", return_value="full brief") as brief, \
         patch("agents.crew._get_positions", return_value={}), \
         patch("agents.crew._get_price", return_value=100.0), \
         patch("agents.market_regime.get_cached_regime",
               return_value={"regime": "Neutral", "score": 50, "reasoning": ""}), \
         patch("knowledge_loader.get_watchlist_entry", return_value={}), \
         patch("knowledge_loader.load_thesis", return_value=""), \
         patch("knowledge_loader.load_philosophy", return_value=""), \
         patch("agents.chase_risk.compute_chase_risk", return_value=None), \
         patch("agents.price_action.compute_price_action", return_value=None), \
         patch("db.get_fundamentals", return_value={"market_cap": 1_000_000_000}), \
         patch("db.get_conviction_calibration", return_value=[]), \
         patch("db.recent_event_verdicts", return_value=prior), \
         patch("db.log_signal", return_value=7) as log_signal, patch("feed.emit"), \
         patch("agents.crew._c6_bar_unrouted"), \
         patch("agents.analyst._call_ollama", side_effect=lambda p, *a, **k: sent.append(p) or reply):
        crew.deep_analyze(dict(event), {"relevant": True})
    assert len(sent) == 1
    triggers = [(c.kwargs.get("provenance") or {}).get("trigger") for c in log_signal.call_args_list]
    trig = next(t for t in triggers if isinstance(t, dict) and t.get("path") == "event")
    # The event dict, the positions and the price (the client is a fresh mock per run).
    brief_args = [(sorted(c.args[0].items()), c.args[1], sorted(c.kwargs.items()))
                  for c in brief.call_args_list]
    return sent[0], brief_args, trig


def test_prompt_and_brief_are_byte_identical_with_the_cluster_record_on_and_off(monkeypatch):
    on_prompt, on_brief, on_trig = _through_real_analyze(monkeypatch, True)
    off_prompt, off_brief, off_trig = _through_real_analyze(monkeypatch, False)
    assert "full brief" in on_prompt                    # the real prompt builder ran
    assert on_prompt.encode() == off_prompt.encode()
    assert on_brief == off_brief                        # the brief builder got the same inputs
    assert len(on_brief) == 1
    sc = on_trig["story_dedup"]["story_cluster"]
    assert sc["cluster_id"] == "NVDA:20261124T103418Z:f905a9"   # the record was made
    assert sc["cluster_size_so_far"] == 2
    assert "story_cluster" not in off_trig["story_dedup"]
    for word in ("story_cluster", "cluster_id", "cluster_size", "f905a9", "cosine"):
        assert word not in on_prompt


def test_the_cluster_record_carries_its_elapsed_ms(on):
    with patch("db.recent_event_verdicts", return_value=_live_prior()):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    ms = rec["story_cluster"]["elapsed_ms"]
    assert isinstance(ms, float) and ms >= 0


def test_no_elapsed_ms_when_the_read_failed_or_the_cluster_raised(on, monkeypatch):
    with patch("db.recent_event_verdicts", side_effect=RuntimeError("db down")):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert "elapsed_ms" not in rec["story_cluster"]
    monkeypatch.setattr(sd, "story_cluster", lambda *a, **k: 1 / 0)
    with patch("db.recent_event_verdicts", return_value=_live_prior()):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert "elapsed_ms" not in rec["story_cluster"]


def test_the_cluster_record_carries_the_torch_thread_status(on, monkeypatch):
    import torch_threads
    monkeypatch.setitem(torch_threads._state, "status", "intra 4, interop set")
    with patch("db.recent_event_verdicts", return_value=_live_prior()):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert rec["story_cluster"]["torch_threads"] == "intra 4, interop set"
    monkeypatch.setitem(torch_threads._state, "status", None)
    with patch("db.recent_event_verdicts", return_value=_live_prior()):
        rec = sd.story_dedup_record("NVDA", {"title": "huang returns", "source": "news"})
    assert rec["story_cluster"]["torch_threads"] is None
