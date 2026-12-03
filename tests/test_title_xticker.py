"""Record-only cross-ticker title record (agents/title_xticker.py, roadmap
04el): the same normalised title screened for another ticker in the last
TITLE_XTICKER_WINDOW_MIN minutes, and whether the outcomes disagree; and
scripts/screen_new_fact_readout.py. The screen, routing and the prompt are
unchanged."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import config
from agents import screener
from agents import title_xticker as tx
from scripts import screen_new_fact_readout as ro

_REAL_RECORD = tx.title_xticker_record          # conftest stubs it per test
NOW = datetime(2026, 11, 24, 21, 27, 48, tzinfo=timezone.utc)     # 16:27:48 ET
TITLE = "Microsoft (MSFT) Is One of the Safest Ways to Own AI"


def _row(ticker, seconds_before, signal="SCREENED_OUT", title=TITLE, url="https://x.com/a",
         new_fact="false", names="false", id_=1, urgency="eod"):
    return {"id": id_, "ticker": ticker, "ts": NOW - timedelta(seconds=seconds_before),
            "signal": signal, "title": title, "url": url, "new_fact": new_fact,
            "urgency": urgency, "names_ticker": names}


# ------------------------------------------------------------ pure parts

def test_norm_title_is_story_dedups_with_the_stored_cap():
    assert tx.norm_title("Hello, World!", "https://x.com") == "hello world"
    gn = "https://news.google.com/rss/articles/abc"
    assert tx.norm_title("Nvidia slides - Reuters", gn) == tx.norm_title("NVIDIA slides", None)
    assert tx.norm_title("Nvidia slides - Reuters", "https://x.com") != tx.norm_title("Nvidia slides", None)
    long = "a" * 250
    assert tx.norm_title(long, None) == "a" * 200
    assert tx.norm_title("", None) is None
    assert tx.norm_title(None, None) is None


def test_match_earlier_keeps_other_tickers_in_the_window_newest_first():
    key = tx.norm_title(TITLE, None)
    rows = [_row("GOOG", 113, id_=1), _row("MSFT", 60, id_=2), _row("AMZN", 40 * 60, id_=3),
            _row("NVDA", 30, title="Something else", id_=4), _row("AAPL", 10, id_=5,
                                                                   signal="SCREENED_IN",
                                                                   new_fact="true", names="true")]
    got = tx.match_earlier(key, "MSFT", rows, NOW, 30)
    assert [e["ticker"] for e in got] == ["AAPL", "GOOG"]
    assert got[1] == {"ticker": "GOOG", "signal_id": 1, "at": (NOW - timedelta(seconds=113)).isoformat(),
                      "seconds_before": 113, "relevant": False, "new_fact": False,
                      "urgency": "eod", "title_names_ticker": False}
    assert got[0]["relevant"] is True
    assert got[0]["new_fact"] is True
    assert tx.match_earlier(None, "MSFT", rows, NOW, 30) == []


def test_match_earlier_ignores_rows_after_now_and_caps_the_list():
    key = tx.norm_title(TITLE, None)
    rows = [_row(f"T{i}", 10 + i, id_=i) for i in range(8)] + [_row("LATE", -5)]
    got = tx.match_earlier(key, "MSFT", rows, NOW, 30)
    assert len(got) == tx.MAX_EARLIER
    assert "LATE" not in [e["ticker"] for e in got]


def test_compare():
    out = {"ticker": "GOOG", "relevant": False, "new_fact": False}
    assert tx.compare(True, True, [out]) == {"disagree_relevant": True, "disagree_new_fact": True,
                                            "disagree": True}
    assert tx.compare(False, False, [out]) == {"disagree_relevant": False, "disagree_new_fact": False,
                                              "disagree": False}
    assert tx.compare(False, None, [out])["disagree_new_fact"] is False      # none: not compared
    assert tx.compare(False, True, [{**out, "new_fact": None}])["disagree_new_fact"] is False
    assert tx.compare(False, True, [out])["disagree"] is True
    assert tx.compare(True, True, [])["disagree"] is False


def test_bool_reads_jsonb_text_and_bools():
    assert tx._bool("true") is True
    assert tx._bool("false") is False
    assert tx._bool(True) is True
    assert tx._bool(None) is None
    assert tx._bool("yes") is None


# ------------------------------------------------------------ the record

class _FakeRedis:
    """Lists with LRANGE/RPUSH/LTRIM/EXPIRE through a MULTI/EXEC pipeline."""
    def __init__(self, fail=None):
        self.lists, self.ttl, self.calls, self.fail = {}, {}, [], fail

    def pipeline(self, transaction=True):
        self.calls.append(("pipeline", transaction))
        return _FakePipe(self)


class _FakePipe:
    def __init__(self, r):
        self.r, self.ops = r, []

    def lrange(self, k, a, b):
        self.ops.append(("lrange", k, a, b))

    def rpush(self, k, v):
        self.ops.append(("rpush", k, v))

    def ltrim(self, k, a, b):
        self.ops.append(("ltrim", k, a, b))

    def expire(self, k, s):
        self.ops.append(("expire", k, s))

    def execute(self):
        if self.r.fail:
            raise self.r.fail
        out = []
        for op in self.ops:
            self.r.calls.append(op[:2] + op[3:] if op[0] == "rpush" else op)
            lst = self.r.lists.setdefault(op[1], [])
            if op[0] == "lrange":
                out.append([v.encode() for v in lst])
            elif op[0] == "rpush":
                lst.append(op[2])
                out.append(len(lst))
            elif op[0] == "ltrim":
                self.r.lists[op[1]] = lst[op[2]:]
                out.append(True)
            else:
                self.r.ttl[op[1]] = op[2]
                out.append(True)
        return out


@pytest.fixture
def fake(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(tx, "title_xticker_record", _REAL_RECORD)
    monkeypatch.setattr(tx, "_redis", lambda timeout_s: r)
    monkeypatch.setattr(config, "TITLE_XTICKER_SHADOW_ENABLED", True)
    return r


def _rec(ticker, seconds_before, relevant=False, new_fact=False, names=False, title=TITLE,
         urgency="eod"):
    return _REAL_RECORD(ticker, title, "https://x.com/a", relevant, new_fact, urgency, names,
                        now=NOW - timedelta(seconds=seconds_before))


def test_the_msft_case_is_a_disagreement(fake):
    first = _rec("GOOG", 113)
    assert first["matched"] == 0
    assert first["entries_read"] == 0
    rec = _rec("MSFT", 0, relevant=True, new_fact=True, names=True, urgency="immediate")
    assert rec["read"] == "ok"
    assert rec["source"] == "redis"
    assert rec["entries_read"] == 1
    assert rec["entries_bad"] == 0
    assert rec["matched"] == 1
    e = rec["earlier"][0]
    assert e == {"ticker": "GOOG", "signal_id": None, "at": (NOW - timedelta(seconds=113)).isoformat(),
                 "seconds_before": 113, "relevant": False, "new_fact": False, "urgency": "eod",
                 "title_names_ticker": False}
    assert rec["relevant"] is True
    assert rec["new_fact"] is True
    assert rec["urgency"] == "immediate"
    assert rec["title_names_ticker"] is True
    assert rec["disagree_relevant"] is True
    assert rec["disagree_new_fact"] is True
    assert rec["disagree"] is True
    assert rec["version"] == tx.VERSION
    assert json.dumps(rec)


def test_one_transactional_round_trip_read_before_the_push(fake):
    _rec("GOOG", 113)
    key = tx.redis_key(tx.norm_title(TITLE, None), config.TRADING_ENV)
    assert key.startswith(f"helios:title_xticker:{config.TRADING_ENV}:")
    assert fake.calls[0] == ("pipeline", True)
    assert [c[0] for c in fake.calls[1:]] == ["lrange", "rpush", "ltrim", "expire"]
    assert fake.calls[1] == ("lrange", key, 0, -1)
    assert fake.calls[3] == ("ltrim", key, -tx.KEEP, -1)
    assert fake.calls[4] == ("expire", key, 30 * 60)
    stored = json.loads(fake.lists[key][0])
    assert stored == {"t": "GOOG", "sid": None, "at": (NOW - timedelta(seconds=113)).isoformat(),
                      "rel": False, "nf": False, "urg": "eod", "nt": False}


def test_a_screen_never_matches_itself_or_its_own_ticker(fake):
    assert _rec("MSFT", 60)["matched"] == 0
    assert _rec("MSFT", 0)["matched"] == 0          # same ticker again


def test_the_list_keeps_the_last_entries_and_old_ones_fall_out_of_the_window(fake):
    for i in range(12):
        _rec(f"T{i}", 3000 - i)                     # ~50 min ago: outside 30 min
    key = tx.redis_key(tx.norm_title(TITLE, None), config.TRADING_ENV)
    assert len(fake.lists[key]) == tx.KEEP
    rec = _rec("MSFT", 0)
    assert rec["entries_read"] == tx.KEEP
    assert rec["matched"] == 0
    for i in range(7):
        _rec(f"N{i}", 100 - i)
    assert _rec("AMD", 0)["matched"] == tx.MAX_EARLIER


def test_other_titles_and_google_news_suffixes(fake):
    _REAL_RECORD("GOOG", "Nvidia slides - Reuters", "https://news.google.com/rss/articles/a",
                 False, False, "eod", False, now=NOW - timedelta(seconds=30))
    r = _REAL_RECORD("NVDA", "NVIDIA slides!", "https://x.com", True, True, "eod", True, now=NOW)
    assert r["matched"] == 1
    assert _rec("MSFT", 0, title="Something else")["matched"] == 0


def test_a_bad_entry_is_counted_not_raised(fake):
    key = tx.redis_key(tx.norm_title(TITLE, None), config.TRADING_ENV)
    fake.lists[key] = ["not json", '{"t": "GOOG"}']
    rec = _rec("MSFT", 0)
    assert rec["entries_bad"] == 2
    assert rec["matched"] == 0


def test_none_when_off_or_without_a_title(fake, monkeypatch):
    assert _REAL_RECORD("MSFT", "", None, True, True, "eod", True) is None
    assert _REAL_RECORD("MSFT", None, None, True, True, "eod", True) is None
    monkeypatch.setattr(config, "TITLE_XTICKER_SHADOW_ENABLED", False)
    assert _rec("MSFT", 0) is None
    assert fake.calls == []


def test_the_window_and_timeout_come_from_config(fake, monkeypatch):
    seen = []
    monkeypatch.setattr(tx, "_redis", lambda timeout_s: seen.append(timeout_s) or fake)
    monkeypatch.setattr(config, "TITLE_XTICKER_WINDOW_MIN", 5)
    monkeypatch.setattr(config, "TITLE_XTICKER_REDIS_TIMEOUT_MS", 250)
    _rec("AMD", 6 * 60)
    _rec("GOOG", 113)
    rec = _rec("MSFT", 0)
    assert seen == [0.25, 0.25, 0.25]
    assert rec["matched"] == 1
    assert rec["timeout_ms"] == 250
    assert fake.calls[-1][2] == 5 * 60


def test_a_redis_failure_is_recorded(fake):
    fake.fail = TimeoutError("Timeout reading from socket")
    rec = _rec("MSFT", 0)
    assert rec["read"] == "error: TimeoutError"
    assert rec["matched"] is None
    assert rec["earlier"] is None


def test_never_raises(fake):
    with patch.object(tx, "compare", side_effect=ValueError("x")):
        assert _rec("MSFT", 0) == {"version": tx.VERSION, "error": "ValueError"}


def test_the_client_has_its_own_short_timeouts(monkeypatch):
    import redis
    seen = {}
    monkeypatch.setattr(tx, "_CLIENT", {})
    monkeypatch.setattr(redis.Redis, "from_url",
                        classmethod(lambda cls, url, **kw: seen.update(url=url, **kw) or "client"))
    assert tx._redis(0.5) == "client"
    assert tx._redis(0.5) == "client"
    assert seen["socket_timeout"] == 0.5
    assert seen["socket_connect_timeout"] == 0.5


def test_no_database_call(fake, monkeypatch):
    import db
    monkeypatch.setattr(db, "_get_conn", lambda: (_ for _ in ()).throw(AssertionError("db")))
    _rec("GOOG", 113)
    assert _rec("MSFT", 0)["matched"] == 1


# ------------------------------------------------------------ in the screen

_YES = '{"relevant": true, "urgency": "immediate", "new_fact": true, "reason": "new info"}'


def _screen(record_fn, reply=_YES, title=TITLE, ticker="MSFT"):
    order = []

    def _call(*a, **k):
        order.append("call")
        return reply

    def _rec(*a, **k):
        order.append("record")
        return record_fn(*a, **k)
    with patch("agents.screener._call_ollama", side_effect=_call), patch("feed.emit"), \
         patch("db.get_position_stop", return_value=None), \
         patch.object(tx, "title_xticker_record", side_effect=_rec):
        r = screener.screen({"ticker": ticker, "source": "news", "title": title,
                             "url": "https://x.com/a", "text": "x"})
    return r, order


def test_the_screen_calls_it_after_the_reply_with_its_outcome():
    seen = []
    r, order = _screen(lambda *a, **k: seen.append(a) or {"version": 1, "probe": True})
    assert order == ["call", "record"]
    (args,) = seen
    assert args[0] == "MSFT"
    assert args[1] == TITLE
    assert args[2] == "https://x.com/a"
    assert args[3] is True
    assert args[4] is True
    assert args[5] == "immediate"
    assert args[6] == r["provenance"]["title_names_ticker"]
    assert r["provenance"]["title_xticker"] == {"version": 1, "probe": True}


def test_the_screen_decision_and_prompt_are_unchanged():
    on, _ = _screen(lambda *a, **k: {"version": 1, "disagree": True})
    off, _ = _screen(lambda *a, **k: None)
    for k in ("relevant", "urgency", "reason", "new_fact", "model_used", "override"):
        assert on.get(k) == off.get(k), k
    assert on["provenance"]["prompt_sha"] == off["provenance"]["prompt_sha"]
    assert on["provenance"]["prompt_template_sha"] == off["provenance"]["prompt_template_sha"]


def test_a_raising_record_leaves_the_screen_alone():
    def _boom(*a, **k):
        raise RuntimeError("x")
    r, _ = _screen(_boom)
    assert r["relevant"] is True
    assert r["provenance"]["title_xticker"] == {"error": "RuntimeError"}


# ------------------------------------------------------------ the readout

def _s(ticker, seconds_before, signal="SCREENED_OUT", new_fact="false", names="false", url="u1",
       title=TITLE, override=None, rec=None, id_=0):
    return {**_row(ticker, seconds_before, signal=signal, title=title, url=url, new_fact=new_fact,
                   names=names, id_=id_), "override": override, "rec": rec}


def test_summarise_counts_passes_downstream_and_disagreements():
    screens = sorted([
        _s("GOOG", 113, id_=1),
        _s("MSFT", 0, signal="SCREENED_IN", new_fact="true", names="true", id_=2,
           rec={"version": 1, "disagree": True}),
        _s("NVDA", -79, id_=3),
        _s("AMD", 600, signal="SCREENED_IN", new_fact="false", url="u2", title="AMD news", id_=4),
        _s("IONQ", 900, signal="SCREENED_IN", new_fact="false", url=None, title="IonQ slips",
           override="held_negative_or_rating", id_=5),
        _s("QBTS", 950, signal="SCREENED_IN", new_fact=None, url="u3", title="Q", id_=6),
    ], key=lambda r: r["ts"])
    verdicts = [
        {"ticker": "MSFT", "ts": NOW + timedelta(minutes=3), "action": "OPEN", "url": "u1", "title": TITLE},
        {"ticker": "AMD", "ts": NOW - timedelta(seconds=500), "action": "HOLD", "url": "u2", "title": "x"},
        {"ticker": "IONQ", "ts": NOW - timedelta(seconds=800), "action": "HOLD", "url": None,
         "title": "IONQ SLIPS!"},
        {"ticker": "AMD", "ts": NOW + timedelta(days=2), "action": "ADD", "url": "u2", "title": "x"},
    ]
    s = ro.summarise(screens, verdicts, 30)
    d = s["days"]["2026-11-24"]
    assert d["screens"] == 6
    assert dict(d["passes"]) == {"true": 1, "false": 2, "none": 1}
    assert dict(d["override"]) == {"false": 1}
    assert dict(d["downstream"]["true"]) == {"OPEN": 1}
    assert dict(d["downstream"]["false"]) == {"HOLD": 2}
    assert d["xt"]["matched"] == 2              # MSFT after GOOG; NVDA after both
    assert d["xt"]["disagree"] == 2             # MSFT vs GOOG, and NVDA (out) vs MSFT (in)
    assert d["xt"]["recorded"] == 1
    assert d["xt"]["recorded_disagree"] == 1


def test_a_long_url_joins_on_its_first_300_characters():
    """The screener row keeps url[:300] (crew.event_item_fields); the
    verdict's trigger keeps the whole url."""
    long_url = "https://news.google.com/rss/articles/" + "A" * 400
    screens = [_s("NVDA", 0, signal="SCREENED_IN", new_fact="false", url=long_url[:300], id_=1)]
    verdicts = [{"ticker": "NVDA", "ts": NOW + timedelta(minutes=7), "action": "HOLD",
                 "url": long_url, "title": "other"}]
    d = ro.summarise(screens, verdicts, 30)["days"]["2026-11-24"]
    assert dict(d["downstream"]["false"]) == {"HOLD": 1}
    other = [{**verdicts[0], "url": long_url[:299] + "B"}]
    d = ro.summarise(screens, other, 30)["days"]["2026-11-24"]
    assert dict(d["downstream"]["false"]) == {"no verdict": 1}


def test_summarise_pairs_and_the_since_filter():
    screens = [_s("GOOG", 113, id_=1),
               _s("MSFT", 0, signal="SCREENED_IN", new_fact="true", names="true", id_=2)]
    s = ro.summarise(screens, [], 30, since=NOW - timedelta(seconds=60))
    d = s["days"]["2026-11-24"]
    assert d["screens"] == 1                    # GOOG only served as the earlier match
    assert d["xt"]["matched"] == 1
    (p,) = s["pairs"]
    assert p["ticker"] == "MSFT"
    assert p["names"] is True
    assert p["earlier"]["ticker"] == "GOOG"
    assert dict(d["downstream"]["true"]) == {"no verdict": 1}


def test_render_masks_dollar_amounts_and_shows_both_sides():
    screens = [_s("GOOG", 113, title="Micron Just Hit a $500 Ceiling", id_=1),
               _s("MU", 0, signal="SCREENED_IN", title="Micron Just Hit a $500 Ceiling", names="true",
                  id_=2)]
    text = ro.render(ro.summarise(screens, [], 30))
    assert "$500" not in text
    assert "Micron Just Hit a $… Ceiling" in text
    assert "| MU | in, new_fact false | yes | GOOG | out, new_fact false | no | 113 |" in text


def test_readout_refuses_without_the_pooler_port(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    with patch.object(ro, "_fetch") as f:
        assert ro.main([]) == 2
    assert not f.called
    assert "6543" in capsys.readouterr().err


def test_readout_main(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "6543")
    with patch.object(ro, "_fetch", return_value=([_s("MSFT", 0)], [])) as f:
        assert ro.main(["--since", "2026-11-24", "--until", "2026-11-25"]) == 0
    assert f.call_args.args[2] == "live"
    assert f.call_args.args[3] == 30.0
    assert "| 2026-11-24 | 1 | 0 |" in capsys.readouterr().out
