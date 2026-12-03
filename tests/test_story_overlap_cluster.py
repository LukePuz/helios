"""story_dedup.overlap_cluster (record only; audit 2026-11-26 10:53 #2):
the overlap-coefficient label beside the Jaccard event_cluster, which stays
byte-identical, on a hand-labelled fixture of 24 NVDA event verdicts of
2026-11-26 (live): the 19 of 05:32-10:28 ET, and five of 11:14-12:43 ET
added after audit 1253 #2 (105786, 105804, 105805, 105856, 105901). No DB.

The fixture holds titles only. Each title is as stored on the verdict's
provenance.trigger.title (read-only SELECT on port 6543, 2026-11-26 11:11 EST;
the five later rows 13:08 EST), except that dollar figures are written as
"$AAA" / "$BBB.B" / "$CCC". 105804's second figure is the same as 105469's,
so both are "$AAA". That keeps each title's token count and moves no pair
below. A Google News link is marked by GN, because only there is the
" - Publisher" suffix dropped.
Each verdict is compared with the earlier verdicts of the fixture only; live,
it is also compared with the day before's.

Hand labels: the three repeat groups of audit 1053 #2, extended by audit
1253 #2 (AI-labelled, trading-bot-13's audits, not Luke's):
  S&P credit warning  105498, 105516, 105674, 105901
  SE Asia halt        105538, 105740, 105805
  Huang's return      105470, 105591, 105609, 105644, 105691, 105856
Every other verdict is its own story (the two Burry titles, 105469 and
105712, and 105786 and 105804, included). A verdict is a positive when an
earlier verdict of its group is in the fixture: 10 positives (105516,
105591, 105609, 105644, 105674, 105691, 105740, 105805, 105856, 105901)
and 24 same-story pairs out of 276.

Precision / recall on this fixture (description only; whether any of these
ever drives a skip is Luke's call):

All 24 verdicts:

| variant | verdicts TP/FP/FN | precision | recall | pairs TP/FP/FN |
|---|---|---|---|---|
| event_cluster: Jaccard >= 0.5 | 0/0/10 | n/a | 0% | 0/0/24 |
| overlap_cluster: overlap >= 0.5, >= 3 shared | 5/1/5 | 83% | 50% | 11/1/13 |
| overlap >= 0.5, >= 3 shared, company name dropped | 3/0/7 | 100% | 30% | 3/0/21 |
| overlap >= 0.5, >= 2 shared, company name dropped | 4/0/6 | 100% | 40% | 8/0/16 |

The 19 morning verdicts alone (as first committed): 0/0/7, 4/1/3 (80% /
57%), 2/0/5 (100% / 29%), 3/0/4 (100% / 43%); pairs 0/0/14, 8/1/6, 2/0/12,
6/0/8.

Of the five later rows, the overlap label catches 105856 (0.6 vs 105691,
3 shared) and misses 105805 (best 0.455 vs 105538, 5 shared; the halt
story from another outlet, 13 tokens against 11) and 105901 (best 0.375 vs
105674, 3 shared; 105498 ties at 0.375 and the more recent one is best).
These are the audit's live event_cluster best_overlap values; the fixture
gives the same ones. The negatives 105786 (best 0.222) and 105804 (0.333)
are not labelled.

The false positive is still 105712 (Burry) with 105516 (S&P): overlap 0.5,
and 3 shared tokens (nvidia, stock, warning). With min_shared 2, or no
minimum, the overlap label scores the same on this fixture. The company-
dropped rows are the any-earlier-pair labels; the stored
best_*_without_company keys give the same verdict counts here
(test_..._reproduce_the_variants)."""
import itertools
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from agents import story_dedup as sd

GN = "https://news.google.com/rss/articles/x"
YF = "https://finance.yahoo.com/news/x"

# (signal_id, UTC time, title, link)
FIXTURE = [
    (105223, "10:32:42", "4 Memory and Storage Stocks Cut by More Than 30% That I'd Buy Now and Hold for the Next Decade", YF),
    (105238, "10:35:37", "Top Analyst Flags 5 Major Risks for NVDA Stock, Says Nvidia Could Stay in ‘Penalty Box’ for 1-2 Quarters - Benzinga", GN),
    (105444, "11:44:13", "Nvidia Is 37.6% Below Its Record. Trim Or Hold?", YF),
    (105445, "11:46:07", "Nvidia, AMD and Micron Stocks Plunge as AI Selloff Deepens", YF),
    (105469, "11:59:44", "Michael Burry Turns Bullish, Exits Nasdaq Shorts but Eyes Nvidia at $AAA", YF),
    (105470, "12:01:22", "Nvidia Wins Three Wall Street Upgrades as Jensen Huang Returns as CEO", YF),
    (105471, "12:02:54", "ETFs Are Net Sellers of NVIDIA (NVDA) on Nov. 24 - Yahoo Finance", GN),
    (105498, "12:13:23", "Nvidia Makes A Record $BBB.B Billion In Revenue. Now S&P Warns Its Credit Rating Could Be Cut In 90 Days.", YF),
    (105499, "12:15:30", "Nvidia Stock (NVDA) on Verge of Forming a ‘Death Cross’ - TipRanks", GN),
    (105516, "12:27:52", "Does S&P's Credit Warning Matter For Nvidia Stock?", YF),
    (105538, "12:42:46", "Nvidia Halts Server Shipments to Southeast Asia: Report. The Stock Can’t Catch a Break. - Barron's", GN),
    (105552, "12:57:49", "US Chip Curbs Can't Shake China's Appetite For Nvidia. Another Chinese Firm Is Buying 5,000 Blackwell GPUs.", YF),
    (105591, "13:28:22", "How Much Is Jensen Huang Worth to Nvidia? The Stock Market Just Gave a Clear Answer", YF),
    (105609, "13:41:53", "Why Did Nvidia (NVDA) Reinstate Jensen Huang As CEO So Quickly?", YF),
    (105644, "14:13:17", "Will Jensen Huang's second act as Nvidia CEO be different?", YF),
    (105674, "14:40:57", "Nvidia’s Reliance on Huang Could Now Hurt Its Credit Rating", YF),
    (105691, "14:57:50", "Jensen Huang is back as the chief at Nvidia", YF),
    (105712, "15:14:14", "Michael Burry Doubles Down on a Warning for Nvidia Stock Investors - TradingView", GN),
    (105740, "15:28:29", "Nvidia halts chip shipments to south-east Asia", YF),
    # Added after audit 1253 #2 (11:14-12:43 ET).
    (105786, "16:14:07", "Worried About a Market Crash? 2 Gold Mining Stocks to Buy Before 2026 Ends.", YF),
    (105804, "16:28:06", "NVIDIA Just Dropped 31% in a Month. Will NVDA Stock Hit $CCC or $AAA First?", YF),
    (105805, "16:29:34", "Nvidia (NASDAQ:NVDA) Halts AI Server Shipments to Four Countries as US Export Curbs Tighten: Report - Stocks Down Under", GN),
    (105856, "17:12:23", "Did Arm CEO Rene Haas Dodge a Bullet With Jensen Huang’s Reinstatement at Nvidia?", YF),
    (105901, "17:43:37", "Nvidia faces credit rating review as S&P flags governance concerns", YF),
]
GROUPS = {"sp": {105498, 105516, 105674, 105901}, "sea": {105538, 105740, 105805},
          "huang": {105470, 105591, 105609, 105644, 105691, 105856}}
GROUP_OF = {sid: g for g, ids in GROUPS.items() for sid in ids}
POSITIVES = {105516, 105591, 105609, 105644, 105674, 105691, 105740, 105805, 105856, 105901}
NVIDIA = frozenset({"nvidia"})


def _ts(hms):
    h, m, s = map(int, hms.split(":"))
    return datetime(2026, 11, 26, h, m, s, tzinfo=timezone.utc)


def _rows():
    return [{"signal_id": sid, "timestamp": _ts(t), "title": title, "url": url, "source": "news"}
            for sid, t, title, url in FIXTURE]


def _records(company=NVIDIA):
    """classify on each fixture verdict against the earlier ones, one
    second after its own time, as the live record is built."""
    rows, out = _rows(), {}
    for k, r in enumerate(rows):
        prior = list(reversed(rows[:k]))            # newest first, as the DB read returns them
        trig = {"path": "event", "source": "news", "title": r["title"], "url": r["url"]}
        out[r["signal_id"]] = sd.classify(trig, prior, r["timestamp"] + timedelta(seconds=1), 24, 24,
                                          cluster_threshold=0.5, ticker="NVDA",
                                          overlap_threshold=0.5, overlap_min_shared=3,
                                          company=company)
    return out


def _counts(predicted):
    return (len(predicted & POSITIVES), len(predicted - POSITIVES), len(POSITIVES - predicted))


def test_the_fixture_has_24_verdicts_10_positives_and_24_same_story_pairs():
    ids = [f[0] for f in FIXTURE]
    assert len(ids) == len(set(ids)) == 24
    assert [_ts(f[1]) for f in FIXTURE] == sorted(_ts(f[1]) for f in FIXTURE)
    order = {sid: k for k, sid in enumerate(ids)}
    pos = {s for s in ids if any(GROUP_OF.get(s) and GROUP_OF.get(s) == GROUP_OF.get(o)
                                 and order[o] < order[s] for o in ids)}
    assert pos == POSITIVES
    assert sum(1 for a, b in itertools.combinations(ids, 2)
               if GROUP_OF.get(a) and GROUP_OF.get(a) == GROUP_OF.get(b)) == 24


def test_the_jaccard_label_finds_none_and_the_overlap_label_five_with_one_false():
    recs = _records()
    jac = {s for s, r in recs.items() if r["event_cluster"]["would_cluster"]}
    ov = {s for s, r in recs.items() if r["overlap_cluster"]["would_cluster"]}
    assert _counts(jac) == (0, 0, 10)
    assert _counts(ov) == (5, 1, 5)
    assert ov - POSITIVES == {105712}
    assert POSITIVES - ov == {105516, 105591, 105609, 105805, 105901}


def test_the_morning_19_alone_as_first_committed():
    morning = {f[0] for f in FIXTURE[:19]}
    recs = _records()
    ov = {s for s in morning if recs[s]["overlap_cluster"]["would_cluster"]}
    pos = POSITIVES & morning
    assert (len(ov & pos), len(ov - pos), len(pos - ov)) == (4, 1, 3)


def test_the_five_later_rows_match_the_audit_best_overlaps():
    recs = _records()
    got = {s: (recs[s]["overlap_cluster"]["best_overlap"], recs[s]["overlap_cluster"]["best_signal_id"],
               recs[s]["overlap_cluster"]["best_shared"], recs[s]["overlap_cluster"]["would_cluster"])
           for s in (105786, 105804, 105805, 105856, 105901)}
    assert got == {105786: (0.222, 105223, 2, False), 105804: (0.333, 105516, 2, False),
                   105805: (0.455, 105538, 5, False), 105856: (0.6, 105691, 3, True),
                   105901: (0.375, 105674, 3, False)}
    # The live Jaccard record stores the same best_overlap and verdict.
    for s, (ov, sid, _, _) in got.items():
        ec = recs[s]["event_cluster"]
        assert (ec["best_overlap"], ec["best_overlap_signal_id"]) == (ov, sid)


def test_the_burry_and_sp_pair_shares_three_tokens_so_min_shared_3_keeps_it():
    a = sd.title_tokens(FIXTURE[9][2], FIXTURE[9][3], "NVDA")       # 105516
    b = sd.title_tokens(FIXTURE[17][2], FIXTURE[17][3], "NVDA")     # 105712
    assert sorted(a & b) == ["nvidia", "stock", "warning"]
    assert sd.token_overlap(a, b) == 0.5
    oc = _records()[105712]["overlap_cluster"]
    assert (oc["n_at_or_above"], oc["first_signal_id"], oc["best_signal_id"]) == (1, 105516, 105516)
    assert (oc["best_overlap"], oc["best_shared"]) == (0.5, 3)
    # Without the company name the pair shares 2 (stock, warning).
    assert oc["best_shared_without_company"] == 2


def _pairs(pred, company=frozenset()):
    tp = fp = fn = 0
    toks = {sid: sd.title_tokens(t, u, "NVDA") - company for sid, _, t, u in FIXTURE}
    for a, b in itertools.combinations([f[0] for f in FIXTURE], 2):
        A, B = toks[a], toks[b]
        hit = bool(A and B) and pred(sd.token_overlap(A, B), sd.token_jaccard(A, B), len(A & B))
        same = GROUP_OF.get(a) is not None and GROUP_OF.get(a) == GROUP_OF.get(b)
        tp, fp, fn = tp + (hit and same), fp + (hit and not same), fn + (not hit and same)
    return tp, fp, fn


def test_the_pair_table_in_the_docstring():
    assert _pairs(lambda o, j, s: j >= 0.5) == (0, 0, 24)
    assert _pairs(lambda o, j, s: o >= 0.5 and s >= 3) == (11, 1, 13)
    assert _pairs(lambda o, j, s: o >= 0.5 and s >= 3, NVIDIA) == (3, 0, 21)
    assert _pairs(lambda o, j, s: o >= 0.5 and s >= 2, NVIDIA) == (8, 0, 16)


def test_the_stored_without_company_keys_reproduce_the_variants():
    recs = _records()
    def at(min_shared):
        return {s for s, r in recs.items()
                if (r["overlap_cluster"]["best_overlap_without_company"] or 0) >= 0.5
                and (r["overlap_cluster"]["best_shared_without_company"] or 0) >= min_shared}
    assert _counts(at(3)) == (3, 0, 7)
    assert _counts(at(2)) == (4, 0, 6)


def test_event_cluster_is_unchanged_by_the_overlap_label():
    rows = _rows()
    for k, r in enumerate(rows):
        prior = list(reversed(rows[:k]))
        trig = {"path": "event", "source": "news", "title": r["title"], "url": r["url"]}
        at = r["timestamp"] + timedelta(seconds=1)
        old = sd.classify(trig, prior, at, 24, 24, cluster_threshold=0.5, ticker="NVDA")
        new = sd.classify(trig, prior, at, 24, 24, cluster_threshold=0.5, ticker="NVDA",
                          overlap_threshold=0.5, overlap_min_shared=3, company=NVIDIA)
        assert "overlap_cluster" not in old
        oc = new.pop("overlap_cluster")
        assert new == old and oc["version"] == sd.OVERLAP_CLUSTER_VERSION
        assert repr(new["event_cluster"]) == repr(old["event_cluster"])


def test_the_record_keys():
    oc = _records()[105740]["overlap_cluster"]
    assert set(oc) == {"version", "method", "threshold", "min_shared", "tokens", "compared",
                       "best_overlap", "best_shared", "best_signal_id", "best_hours_before",
                       "best_overlap_without_company", "best_shared_without_company",
                       "company_tokens", "n_at_or_above", "first_signal_id",
                       "first_hours_before", "would_cluster"}
    assert (oc["method"], oc["threshold"], oc["min_shared"], oc["company_tokens"]) == \
        ("title_token_overlap", 0.5, 3, 1)
    assert (oc["best_signal_id"], oc["best_overlap"], oc["best_shared"]) == (105538, 0.571, 4)
    assert oc["compared"] == 18 and oc["would_cluster"] is True


def test_no_title_tokens_or_no_prior_and_company_not_read():
    t0 = _ts("12:00:00")
    oc = sd.overlap_cluster({"title": "The"}, [], t0, 24, 0.5, 3, "NVDA", NVIDIA)
    assert oc["tokens"] == 0 and oc["would_cluster"] is None and oc["compared"] == 0
    oc = sd.overlap_cluster({"title": "Nvidia halts chip shipments"}, [], t0, 24, 0.5, 3, "NVDA", None)
    assert oc["would_cluster"] is False and oc["company_tokens"] is None
    assert oc["best_overlap_without_company"] is None
    # A title that is only the company name keeps no tokens without it.
    prior = [{"signal_id": 1, "timestamp": t0 - timedelta(hours=1), "title": "Nvidia"}]
    oc = sd.overlap_cluster({"title": "Nvidia"}, prior, t0, 24, 0.5, 1, "NVDA", NVIDIA)
    assert (oc["best_overlap"], oc["best_shared"], oc["would_cluster"]) == (1.0, 1, True)
    assert oc["best_overlap_without_company"] is None and oc["best_shared_without_company"] is None


def test_window_and_order_rules_match_event_cluster():
    t0 = _ts("12:00:00")
    title = "Nvidia halts chip shipments to south-east Asia"
    prior = [{"signal_id": 1, "timestamp": t0 - timedelta(hours=25), "title": title},
             {"signal_id": 2, "timestamp": t0 + timedelta(minutes=1), "title": title},
             {"signal_id": 3, "timestamp": t0 - timedelta(hours=2), "title": title},
             {"signal_id": 4, "timestamp": t0 - timedelta(hours=1), "title": title}]
    oc = sd.overlap_cluster({"title": title}, prior, t0, 24, 0.5, 3, "NVDA", NVIDIA)
    assert oc["compared"] == 2 and oc["n_at_or_above"] == 2
    assert (oc["best_signal_id"], oc["first_signal_id"]) == (4, 3)   # most recent best, earliest first


def test_an_exempt_recheck_is_labelled_false():
    rows = _rows()[:19]                                     # through 105740
    trig = {"path": "event", "source": "stale_entry_recheck", "title": rows[-1]["title"], "url": YF}
    rec = sd.classify(trig, list(reversed(rows[:-1])), rows[-1]["timestamp"], 24, 24,
                      cluster_threshold=0.5, ticker="NVDA", overlap_threshold=0.5, company=NVIDIA)
    assert rec["exempt"] and rec["overlap_cluster"]["would_cluster"] is False
    assert rec["overlap_cluster"]["n_at_or_above"] == 1


def test_company_tokens_reads_the_watchlist_name():
    with patch("knowledge_loader.load_watchlist", return_value={"NVDA": {"company": "Nvidia"},
                                                               "AMD": {"company": "Advanced Micro Devices"}}):
        assert sd.company_tokens("NVDA") == NVIDIA
        assert sd.company_tokens("amd") == frozenset({"advanced", "micro", "devices"})
        assert sd.company_tokens("ZZZZ") == frozenset()
    with patch("knowledge_loader.load_watchlist", side_effect=RuntimeError("x")):
        assert sd.company_tokens("NVDA") is None


@pytest.fixture
def shadow_on(monkeypatch):
    import config
    monkeypatch.setattr(config, "STORY_DEDUP_SHADOW_ENABLED", True)
    monkeypatch.setattr(config, "STORY_DEDUP_WINDOW_HOURS", 24)
    monkeypatch.setattr(config, "STORY_STALE_CUTOFF_HOURS", 24)
    monkeypatch.setattr(config, "STORY_CLUSTER_SHADOW_ENABLED", False)


def test_the_live_record_carries_it_at_the_config_values(shadow_on):
    import config
    rows = _rows()[:19]                                     # through 105740
    prior = [{**r, "timestamp": datetime.now(timezone.utc) - timedelta(hours=1)} for r in rows[:-1]]
    trig = {"path": "event", "source": "news", "title": rows[-1]["title"], "url": YF}
    with patch("db.recent_event_verdicts", return_value=prior), \
         patch("knowledge_loader.load_watchlist", return_value={"NVDA": {"company": "Nvidia"}}):
        rec = sd.story_dedup_record("NVDA", trig)
    oc = rec["overlap_cluster"]
    assert (oc["threshold"], oc["min_shared"]) == (config.STORY_EVENT_CLUSTER_OVERLAP,
                                                   config.STORY_EVENT_CLUSTER_OVERLAP_MIN_SHARED)
    assert (config.STORY_EVENT_CLUSTER_OVERLAP, config.STORY_EVENT_CLUSTER_OVERLAP_MIN_SHARED) == (0.5, 3)
    assert oc["would_cluster"] is True and oc["best_signal_id"] == 105538
    assert rec["version"] == sd.STORY_DEDUP_VERSION == 2 and "event_cluster" in rec


def test_a_failed_read_leaves_the_counts_and_label_none(shadow_on):
    trig = {"path": "event", "source": "news", "title": "Nvidia halts chip shipments", "url": YF}
    with patch("db.recent_event_verdicts", side_effect=RuntimeError("db down")):
        rec = sd.story_dedup_record("NVDA", trig)
    oc = rec["overlap_cluster"]
    assert (oc["compared"], oc["n_at_or_above"], oc["would_cluster"]) == (None, None, None)


def test_the_backfill_call_has_no_overlap_key():
    rows = _rows()
    rec = sd.classify({"title": rows[1]["title"], "url": GN, "source": "news"}, rows[:1],
                      rows[1]["timestamp"], 24, 24)
    assert "overlap_cluster" not in rec and "event_cluster" not in rec
