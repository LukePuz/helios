"""Red-flag held review and sell routing (Luke via claude-jarvis@pc, bus #516)."""
import importlib

import pytest

from agents import red_flag

# Verbatim full titles (signals.provenance.trigger.title, read-only query
# 2026-12-04 evening); the screen log cuts titles at about 60 characters.
NVDA_TITLES = [
    "Nvidia Shares Fall on Report of Delayed 10-Q Filing - Bloomberg.com",
    "Nvidia’s stock slides as report says the company may miss its 10-Q filing deadline - MarketWatch",
    "NVDA Stock Drops On Another 10-Q Delay: ‘No Explanation Will Make It Look Good,’ Says Futurum Chief Analyst - TradingView",
    "Nvidia Stock Plummets on Report It Is Delaying Its 10-Q - Barron's",
    "Nvidia delays 10-Q report after revealing a breakdown in internal safeguards. What else don't investors know?",
    "Nvidia Reportedly Delays 10-Q Filing After Huang's Congressional Grilling",
    "Nvidia shares slide as Semafor reports company expected to delay 10-Q filing",
]


@pytest.mark.parametrize("title", NVDA_TITLES)
def test_every_nvda_late_filing_title_is_a_red_flag(title):
    assert "late_filing" in red_flag.classes(title)


def test_internal_safeguards_title_is_also_internal_controls():
    assert red_flag.classes(NVDA_TITLES[4]) == ["late_filing", "internal_controls"]


@pytest.mark.parametrize("title,expected", [
    ("Acme discloses material weakness in internal control over financial reporting", ["internal_controls"]),
    ("Acme to restate three years of financial results", ["restatement"]),
    ("Acme files NT 10-K, cites need for more time", ["late_filing"]),
    ("Acme's auditor resigns citing disagreements", ["auditor_change"]),
    ("Acme dismisses its auditor after review", ["auditor_change"]),
    ("Acme replaces independent auditor", ["auditor_change"]),
    ("Ernst & Young resigns as Super Micro's auditor", ["auditor_change"]),
])
def test_other_classes(title, expected):
    assert red_flag.classes(title) == expected


@pytest.mark.parametrize("title", [
    "Nvidia files 10-Q with record data-center revenue",
    "Microsoft stock rises after earnings beat",
    "Arista's CEO Is Selling Shares",
    "Analyst says Nvidia controls the AI chip market",
    "CEO resigns amid probe by auditors",
    "",
    None,
])
def test_ordinary_titles_are_not_red_flags(title):
    assert red_flag.classes(title) == []


# Verbatim titles (celery_screen_worker.log, 12-03..12-07) that name the
# late filing without "10-Q" (audit 2026-12-07 15:23 #2), and filing or
# deadline titles from the same logs that are about something else.
FILING_WORDING_TITLES = [
    "Nvidia shares fall amid delayed SEC filing (NVDA:NASDAQ) - S",
    "Nvidia says quarterly earnings filing will be delayed - CNBC",
    "Nvidia stock sinks on SEC filing delay, DOJ investigation, a",
    "Nvidia Just Missed an SEC Filing Deadline for the First Time",
    # Plural (audit 2026-12-08 13:23 #1), verbatim from celery_screen_worker.log 12-08 12:53.
    "Nvidia (NVDA) CEO Testimony And Delayed SEC Filings Put Gove",
]
# Verbatim, the same event in bare wording: left out on purpose, since a
# bare "delays filing" / "missed filing deadline" also fits IPO, drug, 13F,
# lawsuit and disclosure titles (reviews of d7a97e3c and dc94d97c).
BARE_FILING_TITLES_ACCEPTED_MISSES = [
    "Nvidia Slides 7.7% on Filing Delay Report, Health Care Ralli",
    "Nvidia misses filing deadline as investigation widens",
    "Nvidia Reportedly Delays Filing After Huang's Senate Grillin",
    "Coherent Sinks 9% as Nvidia\u2019s Missed Filing Hits AI Optics: ",
    "Cerebras Stock Plummets After Nvidia Filing Delay, NHN Cloud",   # 12-07 16:57:04
]
OTHER_FILING_TITLES = [
    "Amazon Stock (AMZN) Falls 1.7% on Anthropic IPO Filing (Nov ",
    "A SpaceX Permit Filing Sends Bloom Energy Stock Up 18%",
    "AST SpaceMobile Sinks 8% as New Offering Filing Revives Dilu",
    "Tesla Stock (TSLA) Rises 5.2% on EMAG Acquisition Filing (No",
    "CoreWeave (CRWV) Moves up Deadline for $4.3B Loan Sale as St",
    "SueWallSt Reminds Shareholders of a Lead Plaintiff Deadline ",
    "Trump Media Sinks 12% Ahead of Convertible-Note Deadline and",
    "Seagate Stocks Fall 1.6% as Druckenmiller Filing Shows Stake",
    "CoreWeave ups fundraising game, new filing offers 7M shares,",
    "Samsung Stocks Fall 1.75% as Nvidia Filing Jitters Drag Seou",
]


# Synthetic wordings from the review of d7a97e3c: ordinary headline English
# the corpus doesn't contain yet. Each must stay out of late_filing.
SYNTHETIC_NOT_LATE_FILING = [
    "Anthropic IPO filing delayed until 2027, Amazon slips",
    "SpaceX IPO Filing Delay Weighs on Tesla Stock",
    "Lilly's FDA filing delayed after manufacturing issue",
    "Vertex BLA filing delay pushes launch to 2028",
    "Novo postpones filing for obesity pill approval",
    "Cerebras delays filing for IPO as Nvidia rallies",
    "Spirit delays filing for bankruptcy protection",
    "Nvidia discloses $5B Intel stake in filing late Friday",
    "Tesla says in SEC filing late Monday it will cut jobs",
    "Berkshire reveals new Apple sale in a late filing",
    "Tesla Missouri filing shows plan for new plant",
    "Intuit falls as IRS delays filing deadline to May",
    "Apple patent filing delays frustrate suppliers",
    "Boeing merger filing delayed by EU regulators",
    "Druckenmiller 13F filing late Tuesday shows Nvidia exit",
    "Microsoft antitrust filing postponed by judge",
    "Google delays filing its appeal in ad tech case",
    "Amazon late filing fee waived by court",
    "Miss Filing named CFO of Oracle",
    "Trump Media delays the filing of merger proxy",
]
SYNTHETIC_NOT_LATE_FILING += [
    "Pelosi's delayed filing shows Nvidia buy",
    "Lawmaker missed filing deadline on Nvidia stock trades",
    "SEC delays filing deadline for 13F reports",
    "IRS again delays filing deadline",
    "Novo delays filing until 2027",
    "Apple delays filing appeal",
    "IPO SEC filing delayed",
    "ETF filing delayed by SEC",
    "SEC filing delays Solana ETF decision",
    "SEC filings delayed by government shutdown",
    "Shutdown delays SEC filings",
    "8-K filing delayed",
    "TAX FILING DELAYED",
]
SYNTHETIC_LATE_FILING = [
    "Nvidia annual filing delayed",
    "Nvidia's SEC filing has been delayed",
    "Nvidia quarterly filing now delayed until January",
    "Nvidia delays its SEC filing",
]


@pytest.mark.parametrize("title", SYNTHETIC_NOT_LATE_FILING)
def test_synthetic_other_filing_wordings_stay_out(title):
    assert "late_filing" not in red_flag.classes(title)


@pytest.mark.parametrize("title", SYNTHETIC_LATE_FILING)
def test_synthetic_late_filing_wordings_match(title):
    assert "late_filing" in red_flag.classes(title)


@pytest.mark.parametrize("title", BARE_FILING_TITLES_ACCEPTED_MISSES)
def test_bare_filing_wordings_are_accepted_misses(title):
    assert "late_filing" not in red_flag.classes(title)


@pytest.mark.parametrize("title", FILING_WORDING_TITLES)
def test_late_filing_without_10q_wording_is_a_red_flag(title):
    assert "late_filing" in red_flag.classes(title)


@pytest.mark.parametrize("title", OTHER_FILING_TITLES)
def test_other_filings_and_deadlines_are_not_late_filing(title):
    assert "late_filing" not in red_flag.classes(title)


class _Redis:
    def __init__(self, fail=False):
        self.keys, self.fail = {}, fail

    def set(self, k, v, nx=False, ex=None):
        if self.fail:
            raise ConnectionError("down")
        if nx and k in self.keys:
            return None
        self.keys[k] = v
        return True


def test_queues_once_per_class_per_day(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    r, sent = _Redis(), []
    enq = lambda *a: sent.append(a)
    rec = red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=enq, redis=r)
    assert rec["queued"] == "late_filing" and rec["classes_sha"] == red_flag.CLASSES_SHA
    again = red_flag.maybe_queue("NVDA", NVDA_TITLES[1], True, enqueue=enq, redis=r)
    assert again["queued"] is None and again["skipped"] == "already_reviewed_today"
    # A new class the same day gets its own review.
    third = red_flag.maybe_queue("NVDA", NVDA_TITLES[4], True, enqueue=enq, redis=r)
    assert third["queued"] == "internal_controls"
    assert [a[1] for a in sent] == ["late_filing", "internal_controls"]


def test_nothing_when_off_unheld_or_unmatched(monkeypatch):
    import config
    sent = []
    enq = lambda *a: sent.append(a)
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", False)
    assert red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=enq, redis=_Redis()) is None
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    assert red_flag.maybe_queue("NVDA", NVDA_TITLES[0], False, enqueue=enq, redis=_Redis()) is None
    assert red_flag.maybe_queue("NVDA", "Nvidia rises", True, enqueue=enq, redis=_Redis()) is None
    assert sent == []


def test_redis_or_enqueue_failure_queues_nothing_and_never_raises(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    rec = red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=lambda *a: None,
                               redis=_Redis(fail=True))
    assert rec["skipped"] == "redis_unavailable" and rec["queued"] is None

    def boom(*a):
        raise RuntimeError("broker")
    rec = red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=boom, redis=_Redis())
    assert rec["skipped"] == "enqueue_failed" and rec["queued"] is None


def test_review_event_asks_hold_trim_exit():
    ev = red_flag.review_event("NVDA", "internal_controls", NVDA_TITLES[4])
    assert ev["source"] == "red_flag" and ev["type"] == "red flag review"
    assert "hold, trim or exit" in ev["text"] and "pass_to_risk" in ev["text"]
    assert NVDA_TITLES[4] in ev["text"]


def test_task_registered_and_beat_unchanged():
    import tasks
    assert "tasks.review_red_flag_hit" in tasks.app.tasks
    assert not any("red_flag" in k for k in tasks.app.conf.beat_schedule)


def _review_stubs(monkeypatch, verdict):
    from agents import crew, trim_exit
    import ibkr
    import agents.market_regime as mr
    calls = {"routed": [], "unrouted": [], "apply_path": None, "event": None}
    monkeypatch.setattr(ibkr, "IBKRClient", lambda: object())
    monkeypatch.setattr(crew, "_get_positions", lambda c, strict=False: {"NVDA": {"qty": 2}})
    monkeypatch.setattr(mr, "get_cached_regime", lambda: {"regime": "Neutral"})

    def analyze(t, c, p, r, event=None, path=None, held_review=False):
        calls["event"], calls["path"] = event, path
        return dict(verdict)
    monkeypatch.setattr(crew, "_analyze_held_position", analyze)
    monkeypatch.setattr(crew, "_capture_latest_thesis", lambda t, r: None)

    def apply(result, path, **k):
        calls["apply_path"] = path
        return result
    monkeypatch.setattr(trim_exit, "apply", apply)
    monkeypatch.setattr(crew, "_route_guarded", lambda r, g, c: calls["routed"].append(r))
    monkeypatch.setattr(crew, "_c6_bar_unrouted", lambda r, g, c: calls["unrouted"].append(r))
    return crew, calls


def test_review_routes_a_flagged_trim(monkeypatch):
    crew, calls = _review_stubs(monkeypatch, {"ticker": "NVDA", "action": "TRIM", "conviction": 6,
                                              "pass_to_risk": True})
    out = crew.review_red_flag("NVDA", "late_filing", NVDA_TITLES[0])
    assert out["action"] == "TRIM"
    assert calls["path"] == "red_flag_review" and calls["apply_path"] == "red_flag_review"
    assert calls["event"]["red_flag_class"] == "late_filing"
    assert len(calls["routed"]) == 1 and calls["unrouted"] == []


def test_review_holds_without_routing(monkeypatch):
    crew, calls = _review_stubs(monkeypatch, {"ticker": "NVDA", "action": "HOLD", "conviction": 6,
                                              "pass_to_risk": False})
    crew.review_red_flag("NVDA", "late_filing", NVDA_TITLES[0])
    assert calls["routed"] == [] and len(calls["unrouted"]) == 1


def test_review_skipped_when_not_held(monkeypatch):
    crew, calls = _review_stubs(monkeypatch, {"action": "HOLD"})
    monkeypatch.setattr(crew, "_get_positions", lambda c, strict=False: {"MSFT": {"qty": 1}})
    assert crew.review_red_flag("NVDA", "late_filing", NVDA_TITLES[0]) is None
    assert calls["event"] is None


def test_red_flag_review_is_a_held_review_path():
    from agents import crew, analyst
    import config
    assert "red_flag_review" in crew._HELD_REVIEW_PATHS
    assert "red_flag_review" in analyst._PRIOR_VERDICTS_REVIEW_PATHS
    assert "red_flag_review" in config.NEWS_TIMELINE_PATHS


def test_prompt_lets_a_sell_at_conviction_5_route():
    from agents import analyst
    import inspect
    src = inspect.getsource(analyst)
    assert "At conviction 5 or above, set pass_to_risk to true on a TRIM or EXIT" in src
    assert "Set pass_to_risk to true ONLY if action is OPEN or ADD" not in src


def test_trim_exit_live_and_red_flag_default_on(monkeypatch):
    import config
    import dotenv
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    monkeypatch.delenv("TRIM_EXIT_LIVE", raising=False)
    monkeypatch.delenv("RED_FLAG_REVIEW_ENABLED", raising=False)
    try:
        fresh = importlib.reload(config)
        assert fresh.TRIM_EXIT_LIVE is True and fresh.RED_FLAG_REVIEW_ENABLED is True
        assert fresh.TRIM_EXIT_LIVE_CONTEXTS == ("earnings_pre",)
    finally:
        importlib.reload(config)


class _DelRedis(_Redis):
    def delete(self, k):
        self.keys.pop(k, None)


def test_enqueue_failure_frees_the_key_for_a_retry(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    r, sent = _DelRedis(), []

    def boom(*a):
        raise RuntimeError("broker")
    assert red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=boom, redis=r)["skipped"] == "enqueue_failed"
    assert r.keys == {}
    rec = red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=lambda *a: sent.append(a), redis=r)
    assert rec["queued"] == "late_filing" and len(sent) == 1


def test_a_title_about_another_company_queues_nothing(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    sent = []
    rec = red_flag.maybe_queue("NVDA", "SMCI delays 10-K filing", True, enqueue=lambda *a: sent.append(a),
                               redis=_Redis(), names_ticker=False)
    assert rec["skipped"] == "title_names_another_company" and sent == []


def test_off_hours_review_waits_for_the_open(monkeypatch):
    from datetime import datetime, timezone
    import market_data
    import tasks
    calls = []
    monkeypatch.setattr(tasks.review_red_flag_hit, "apply_async", lambda args, **kw: calls.append(kw))
    opens = datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(market_data, "is_market_hours", lambda now=None: False)
    monkeypatch.setattr(market_data, "next_market_open", lambda now=None: opens)
    red_flag._enqueue("NVDA", "late_filing", NVDA_TITLES[0])
    assert calls[0]["queue"] == tasks.LLM_QUEUE_HELD
    assert calls[0]["eta"] == opens.replace(minute=35)
    monkeypatch.setattr(market_data, "is_market_hours", lambda now=None: True)
    red_flag._enqueue("NVDA", "late_filing", NVDA_TITLES[0])
    assert "eta" not in calls[1] and calls[1]["expires"] == 6 * 3600


def test_unreadable_positions_free_the_key(monkeypatch):
    crew, calls = _review_stubs(monkeypatch, {"action": "HOLD"})
    monkeypatch.setattr(crew, "_get_positions", lambda c, strict=False: None)
    released = []
    monkeypatch.setattr(red_flag, "release", lambda t, c, redis=None, day=None: released.append((t, c, day)))
    assert crew.review_red_flag("NVDA", "late_filing", NVDA_TITLES[0], "2026-12-07") is None
    assert released == [("NVDA", "late_filing", "2026-12-07")] and calls["event"] is None


# ---- sales on the model's own flag ----

def _guard(monkeypatch, pending=None, pending_raises=False, last=None, last_raises=False, cooldown=5):
    from agents import crew, trim_exit
    import config
    import db

    def pend(t, now):
        if pending_raises:
            raise ConnectionError("db")
        return {"pending": bool(pending), "sources": pending or []}
    monkeypatch.setattr(trim_exit, "_pending_sell", pend)

    def since(t, s, until=None):
        if last_raises:
            raise ConnectionError("db")
        return last
    monkeypatch.setattr(db, "sell_trades_since", since)
    monkeypatch.setattr(config, "TRIM_EXIT_COOLDOWN_DAYS", cooldown)
    return crew


def test_guard_passes_a_first_sale(monkeypatch):
    crew = _guard(monkeypatch)
    assert crew._model_sell_guard("NVDA", "TRIM") is None
    assert crew._model_sell_guard("NVDA", "EXIT") is None


def test_guard_stops_any_sale_while_one_is_pending(monkeypatch):
    crew = _guard(monkeypatch, pending=["awaiting_fill"])
    for action in ("TRIM", "EXIT"):
        g = crew._model_sell_guard("NVDA", action)
        assert g["reason"] == "pending_sell" and g["sources"] == ["awaiting_fill"]


def test_guard_stops_a_second_trim_but_not_an_exit(monkeypatch):
    crew = _guard(monkeypatch, last={"n": 1, "last_trade_id": 7, "last_recorded_at": "2026-12-07T14:40:00Z"})
    g = crew._model_sell_guard("NVDA", "TRIM")
    assert g["reason"] == "cooldown" and g["last_trade_id"] == 7
    assert crew._model_sell_guard("NVDA", "EXIT") is None


def test_guard_fails_closed_for_a_trim_only(monkeypatch):
    crew = _guard(monkeypatch, pending_raises=True)
    assert crew._model_sell_guard("NVDA", "TRIM")["reason"] == "read_error"
    assert crew._model_sell_guard("NVDA", "EXIT") is None
    crew = _guard(monkeypatch, last_raises=True)
    assert crew._model_sell_guard("NVDA", "TRIM")["reason"] == "read_error"


def test_guard_cooldown_zero_allows_a_second_trim(monkeypatch):
    crew = _guard(monkeypatch, last={"n": 1}, cooldown=0)
    assert crew._model_sell_guard("NVDA", "TRIM") is None


def test_second_model_trim_is_not_routed(monkeypatch):
    """Through _route_to_approval: a model-flag TRIM after a recorded SELL
    writes SELL_GUARD_SKIPPED and creates no approval."""
    from agents import crew
    crew_mod = _guard(monkeypatch, last={"n": 1, "last_trade_id": 9})
    rows, approvals = [], []
    monkeypatch.setattr(crew_mod, "_log_route_exit", lambda t, k, r, why, extra=None: rows.append((k, extra)))
    monkeypatch.setattr(crew_mod, "_get_positions", lambda c, strict=False: {"NVDA": {"qty": 2, "current_price": 1}})
    import db
    monkeypatch.setattr(db, "log_pending_approval", lambda *a, **k: approvals.append(a), raising=False)
    monkeypatch.setattr(db, "has_active_approval", lambda *a, **k: False, raising=False)
    result = {"ticker": "NVDA", "action": "TRIM", "conviction": 6, "pass_to_risk": True,
              "thesis_bucket": "Compounder", "reasoning": "r"}
    crew._route_to_approval(result, {"regime": "Neutral"}, object())
    assert ("SELL_GUARD_SKIPPED" in [k for k, _ in rows]) and approvals == []


def test_off_hours_items_share_the_next_session_key(monkeypatch):
    from datetime import datetime, timezone
    import market_data
    opens = datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(market_data, "is_market_hours", lambda now=None: False)
    monkeypatch.setattr(market_data, "next_market_open", lambda now=None: opens)
    assert red_flag._session_day(datetime(2026, 12, 5, 23, 0, tzinfo=timezone.utc)) == "2026-12-07"
    monkeypatch.setattr(market_data, "is_market_hours", lambda now=None: True)
    assert red_flag._session_day(datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc)) == "2026-12-04"


def test_the_queued_day_reaches_the_task(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    monkeypatch.setattr(red_flag, "_session_day", lambda now=None: "2026-12-07")
    sent = []
    red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=lambda *a: sent.append(a), redis=_Redis())
    assert sent == [("NVDA", "late_filing", NVDA_TITLES[0], "2026-12-07")]


# ---- limitations audit 2026-12-05 19:23 #1 and #3 ----

def test_basket_title_queues_nothing_and_records_the_others(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    sent, r = [], _Redis()
    rec = red_flag.maybe_queue("AMD", "Nvidia, AMD fall as Nvidia delays 10-Q", True,
                               enqueue=lambda *a: sent.append(a), redis=r,
                               names_ticker=True, others_named=["NVDA"])
    assert sent == [] and r.keys == {}
    assert rec["skipped"] == "multi_company_title" and rec["others_named"] == ["NVDA"]
    assert rec["classes"] == ["late_filing"] and rec["queued"] is None


def test_single_company_title_still_queues(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    sent = []
    rec = red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=lambda *a: sent.append(a),
                               redis=_Redis(), names_ticker=True, others_named=[])
    assert rec["queued"] == "late_filing" and len(sent) == 1


@pytest.mark.parametrize("ticker,title,expected", [
    ("AMD", "Nvidia, AMD fall as Nvidia delays 10-Q", ["NVDA"]),
    ("AMD", "AMD rises as Nvidia delays 10-Q filing", ["NVDA"]),
    ("NVDA", "NVDA, CRWV, ORCL, AMD, AVGO Stocks Plunge After Report Says Nvidia delays 10-Q", []),
    ("CRWV", "NVDA, CRWV, ORCL, AMD, AVGO Stocks Plunge After Report Says Nvidia delays 10-Q",
     ["AMD", "AVGO", "NVDA", "ORCL"]),
    ("NVDA", "Nvidia delays 10-Q filing after review of Microsoft, Amazon cloud contracts", []),
    ("CRWV", "CoreWeave delays 10-Q; Microsoft is its largest customer", []),
    ("AMD", "AMD restates results after internal controls review; Arm-based chips not affected", []),
    ("NVDA", "Nvidia delays 10-Q filing amid AI boom; shares fall", []),
    ("NVDA", "CoreWeave, backed by Nvidia, delays 10-Q", ["CRWV"]),
    ("CRWV", "CoreWeave, backed by Nvidia, delays 10-Q", ["NVDA"]),
    ("CRWV", "Nvidia-backed CoreWeave delays 10-Q", []),
    ("NVDA", "Nvidia-backed CoreWeave delays 10-Q", ["CRWV"]),
    ("NVDA", "Delayed 10-Q: Nvidia says filing slips; AMD unaffected", ["AMD"]),
])
def test_others_named_against_the_real_watchlist(ticker, title, expected):
    from agents import screener
    assert red_flag.classes(title), title
    assert screener._red_flag_others_named(ticker, title) == expected


def test_others_named_unreadable_watchlist(monkeypatch):
    import knowledge_loader
    from agents import screener
    monkeypatch.setattr(knowledge_loader, "load_watchlist", lambda: 1 / 0)
    assert screener._red_flag_others_named("NVDA", "x") is None


def test_skip_leaves_the_key_so_a_clean_title_still_queues(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    sent, r = [], _Redis()
    red_flag.maybe_queue("AMD", "Nvidia, AMD fall as Nvidia delays 10-Q", True,
                         enqueue=lambda *a: sent.append(a), redis=r, others_named=["NVDA"])
    rec = red_flag.maybe_queue("AMD", "AMD delays 10-Q filing", True,
                               enqueue=lambda *a: sent.append(a), redis=r, others_named=[])
    assert rec["queued"] == "late_filing" and len(sent) == 1


def test_screener_skips_the_attribution_work_when_off():
    import inspect
    from agents import screener
    src = inspect.getsource(screener.screen)
    assert 'getattr(config, "RED_FLAG_REVIEW_ENABLED", False)' in src
    assert "others_named=_red_flag_others_named(ticker, title) if _rf_match else None" in src


def test_match_start():
    assert red_flag.match_start("Nvidia delays 10-Q filing") == len("Nvidia ")
    assert red_flag.match_start("Nvidia rises") is None


def test_key_outlives_a_weekend():
    from datetime import datetime, timezone
    sat = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)        # Sat 05:00 ET
    ttl = red_flag._key_ttl("2026-12-07", now=sat)
    sun_evening = datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc)  # Sun 18:30 ET
    assert ttl > (sun_evening - sat).total_seconds()
    assert ttl >= red_flag._KEY_TTL_S
    # ends an hour after the session day: Tue 01:00 ET = 06:00 UTC
    assert ttl == int((datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc) - sat).total_seconds())
    assert red_flag._key_ttl("bad", now=sat) == red_flag._KEY_TTL_S


def test_queue_uses_the_session_ttl(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    monkeypatch.setattr(red_flag, "_session_day", lambda now=None: "2026-12-07")
    monkeypatch.setattr(red_flag, "_key_ttl", lambda day, now=None: 4242)
    seen = {}

    class R(_Redis):
        def set(self, k, v, nx=False, ex=None):
            seen["ex"] = ex
            return super().set(k, v, nx=nx, ex=ex)
    red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=lambda *a: None, redis=R())
    assert seen["ex"] == 4242


@pytest.mark.parametrize("verdict", [None, {"action": "SKIP", "review_error": "TimeoutError"},
                                     {"action": "SKIP"}, {"ticker": "NVDA"},
                                     {"action": "WATCH", "conviction": 1, "model_used": "stub"}])
def test_no_usable_verdict_backs_off(monkeypatch, verdict):
    crew, calls = _review_stubs(monkeypatch, {})
    monkeypatch.setattr(crew, "_analyze_held_position", lambda *a, **k: verdict)
    backed, released = [], []
    monkeypatch.setattr(red_flag, "backoff", lambda t, c, redis=None, day=None, seconds=1800: backed.append((t, c, day)))
    monkeypatch.setattr(red_flag, "release", lambda *a, **k: released.append(a))
    crew.review_red_flag("NVDA", "late_filing", NVDA_TITLES[0], "2026-12-07")
    assert backed == [("NVDA", "late_filing", "2026-12-07")] and released == []
    assert calls["routed"] == []


def test_exception_before_a_verdict_backs_off(monkeypatch):
    crew, calls = _review_stubs(monkeypatch, {})

    def boom(*a, **k):
        raise RuntimeError("brief")
    monkeypatch.setattr(crew, "_analyze_held_position", boom)
    backed = []
    monkeypatch.setattr(red_flag, "backoff", lambda t, c, redis=None, day=None, seconds=1800: backed.append((t, c, day)))
    with pytest.raises(RuntimeError):
        crew.review_red_flag("NVDA", "late_filing", NVDA_TITLES[0], "2026-12-07")
    assert backed == [("NVDA", "late_filing", "2026-12-07")]


def test_backoff_shortens_the_key_and_blocks_a_retry_within_the_window(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    monkeypatch.setattr(red_flag, "_session_day", lambda now=None: "2026-12-07")
    seen = []

    class R(_Redis):
        def set(self, k, v, nx=False, ex=None):
            seen.append((k, nx, ex))
            return super().set(k, v, nx=nx, ex=ex)
    r = R()
    red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=lambda *a: None, redis=r)
    red_flag.backoff("NVDA", "late_filing", redis=r, day="2026-12-07")
    assert seen[-1] == ("helios:red_flag:NVDA:late_filing:2026-12-07", False, 1800)
    again = red_flag.maybe_queue("NVDA", NVDA_TITLES[0], True, enqueue=lambda *a: None, redis=r)
    assert again["skipped"] == "already_reviewed_today"
    red_flag.backoff("NVDA", "late_filing", redis=_Redis(fail=True), day="2026-12-07")   # never raises


def test_usable_verdict_keeps_the_key(monkeypatch):
    crew, calls = _review_stubs(monkeypatch, {"ticker": "NVDA", "action": "HOLD", "conviction": 6,
                                              "pass_to_risk": False, "model_used": "qwen2.5:72b"})
    backed = []
    monkeypatch.setattr(red_flag, "backoff", lambda *a, **k: backed.append(a))
    crew.review_red_flag("NVDA", "late_filing", NVDA_TITLES[0], "2026-12-07")
    assert backed == []


# ---- limitations audit 2026-12-05 21:23 #1 and #3 ----

@pytest.mark.parametrize("ticker,title,reason", [
    ("NVDA", "Nvidia supplier Super Micro delays 10-K filing", "counterparty"),
    ("NVDA", "Super Micro, an Nvidia partner, delays annual report", "aside"),
    ("NVDA", "Nvidia partner Super Micro's auditor resigns", "counterparty"),
    ("MSFT", "Microsoft-backed OpenAI restates revenue figures", "hyphen_owner"),
    ("AVGO", "Broadcom customer Super Micro discloses material weakness", "counterparty"),
    ("NVDA", "Nvidia, Super Micro: SMCI delays 10-K again", "counterparty"),
    ("AMD", "AMD shares slip on report of delayed 10-Q filing at Nvidia", "at_other"),
    ("AMD", "AMD falls after auditor resigns at Nvidia", "at_other"),
])
def test_non_watchlist_or_postposed_subject_is_not_pinned_on_the_held_name(ticker, title, reason):
    from agents import screener
    assert red_flag.classes(title), title
    assert screener._red_flag_unattributed(ticker, title) == reason


@pytest.mark.parametrize("title", NVDA_TITLES + [
    "Nvidia Shares Fall After Company Delays 10-Q Filing",
    "Nvidia delays 10-Q filing by two weeks",
    "Nvidia delays 10-Q filing until Friday",
    "Nvidia's auditor resigns after review",
    "Nvidia (NVDA) delays quarterly report, cites review",
    "Exclusive: Nvidia to delay 10-Q as audit committee reviews deals",
    "Nvidia delays 10-Q filing; Intel shares rise",
    "Nvidia (NVDA) delays 10-Q; AMD (AMD) shares slide",
])
def test_real_held_name_flags_stay_pinned(title):
    from agents import screener
    assert red_flag.classes(title), title
    assert screener._red_flag_unattributed("NVDA", title) is None
    assert screener._red_flag_others_named("NVDA", title) == []


def test_ticker_tag_is_not_an_aside():
    from agents import screener
    assert not screener._rf_closes_aside("(NVDA)")
    assert not screener._rf_closes_aside("(NASDAQ:NVDA)")
    assert screener._rf_closes_aside("Nvidia,")
    assert screener._rf_closes_aside("(backed)")


def test_unattributed_title_queues_nothing(monkeypatch):
    import config
    monkeypatch.setattr(config, "RED_FLAG_REVIEW_ENABLED", True)
    sent, r = [], _Redis()
    rec = red_flag.maybe_queue("NVDA", "Nvidia supplier Super Micro delays 10-K filing", True,
                               enqueue=lambda *a: sent.append(a), redis=r, names_ticker=True,
                               others_named=[], unattributed="apposition")
    assert sent == [] and r.keys == {}
    assert rec["skipped"] == "not_about_ticker" and rec["attribution"] == "apposition"


def test_screener_passes_unattributed_only_when_on():
    import inspect
    from agents import screener
    assert "unattributed=_red_flag_unattributed(ticker, title) if _rf_match else None" \
        in inspect.getsource(screener.screen)


def test_unattributed_never_raises(monkeypatch):
    import knowledge_loader
    from agents import screener
    monkeypatch.setattr(knowledge_loader, "load_watchlist", lambda: 1 / 0)
    assert screener._red_flag_unattributed("NVDA", "Nvidia delays 10-Q") is None


def test_no_usable_verdict_routes_nothing_and_writes_no_rule_row(monkeypatch):
    crew, calls = _review_stubs(monkeypatch, {"action": "WATCH", "conviction": 1, "model_used": "stub"})
    monkeypatch.setattr(red_flag, "backoff", lambda *a, **k: None)
    crew.review_red_flag("NVDA", "late_filing", NVDA_TITLES[0], "2026-12-07")
    assert calls["apply_path"] is None and calls["routed"] == [] and calls["unrouted"] == []


# Probe set from the fresh review of d8516afd (85 headlines; expectation is
# whether the held name is the red flag's subject). Known residual, still
# queued (the analyst sees the title): an unknown company inside a comma
# aside ("Oracle falls after Crusoe, its data-center partner, delays ..."),
# and title-case "Microsoft Cloud Partner Rackspace Restates Results".
_ATTRIBUTION_PROBE = [
    ('AMD', 'AMD slips as Super Micro delays 10-K filing', 'skip'),
    ('AMD', 'AMD Falls After Super Micro Delays 10-K Filing - Bloomberg.com', 'skip'),
    ('AMD', 'AMD Falls After Auditor Resigns At Super Micro', 'skip'),
    ('AMD', 'AMD Shares Slip On Report Of Delayed 10-Q Filing At Nvidia', 'skip'),
    ('AMD', 'AMD slides as Smart Global Holdings delays 10-K', 'skip'),
    ('AMD', 'AMD slides as server maker Penguin Solutions delays 10-K', 'skip'),
    ('NVDA', 'Nvidia Supplier Super Micro Delays 10-K Filing - Bloomberg.com', 'skip'),
    ('NVDA', 'Nvidia falls as Super Micro delays 10-K again', 'skip'),
    ('NVDA', "Nvidia's Biggest Server Partner Super Micro Delays Annual Report", 'skip'),
    ('NVDA', "Nvidia-backed Figure AI's auditor resigns", 'skip'),
    ('NVDA', 'Nvidia shares dip as Applied Digital peer Soluna delays 10-K', 'skip'),
    ('NVDA', 'Nvidia (NVDA) Falls as Super Micro Discloses Material Weakness', 'skip'),
    ('NVDA', 'Chip stocks: Nvidia down after Wolfspeed delays 10-K', 'skip'),
    ('MSFT', 'Microsoft-Backed OpenAI Restates Revenue Figures - WSJ', 'skip'),
    ('MSFT', 'Microsoft falls after Oracle restates results', 'skip'),
    ('MSFT', 'Microsoft slips as Lumen Technologies restates results', 'skip'),
    ('AVGO', 'Broadcom falls as VMware customer Rackspace restates results', 'skip'),
    ('AVGO', 'Broadcom Slides as Hock Tan Ally Marvell Delays 10-Q', 'skip'),
    ('AVGO', 'Broadcom down after Super Micro delays 10-K', 'skip'),
    ('ORCL', 'Oracle slides as customer OpenAI restates revenue', 'skip'),
    ('ORCL', 'Oracle drops as TikTok parent ByteDance delays annual report', 'skip'),
    ('CRWV', 'CoreWeave Falls as Core Scientific Delays 10-K', 'skip'),
    ('CRWV', 'CoreWeave slips after Galaxy Digital delays 10-K', 'skip'),
    ('CRWV', 'CoreWeave, Nebius fall as Applied Digital delays 10-K', 'skip'),
    ('CRWV', 'CoreWeave drops as landlord Core Scientific restates results', 'skip'),
    ('NVDA', 'Nvidia, Super Micro fall; Supermicro delays 10-K', 'skip'),
    ('NVDA', 'Super Micro delays 10-K; Nvidia (NVDA) shares fall', 'skip'),
    ('NVDA', 'Material weakness at Super Micro weighs on Nvidia', 'skip'),
    ('NVDA', 'Why Nvidia Fell Today: Super Micro Delays 10-K', 'skip'),
    ('NVDA', "Nvidia Stock Falls. Super Micro Delays Its 10-K. - Barron's", 'skip'),
    ('NVDA', 'Nvidia Stock Dips As Supplier SK Hynix Restates Results', 'skip'),
    ('NVDA', 'Nvidia shares slide after Semafor reports Dell expected to delay 10-K filing', 'skip'),
    ('NVDA', 'Nvidia delays 10-Q, report by Bloomberg', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing, per report from Reuters', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing by Nov. 15', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing by Two Weeks', 'queue'),
    ('NVDA', 'Nvidia Delays 10-Q Filing By Two Weeks', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing after warning from Deloitte', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing at request of Audit Committee', 'queue'),
    ('NVDA', "Nvidia delays 10-Q filing at SEC's request", 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing; Shares Fall 5% at Nasdaq open', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing from Monday to Thursday', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing by Up To Five Days', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q, cites review by PwC', 'queue'),
    ('NVDA', 'Nvidia, the chipmaker, delays 10-Q', 'queue'),
    ('NVDA', 'Nvidia, citing internal review, delays 10-Q filing', 'queue'),
    ('NVDA', "Nvidia, after Huang's grilling, delays 10-Q filing", 'queue'),
    ('NVDA', 'Nvidia (NASDAQ: NVDA) delays 10-Q filing', 'queue'),
    ('ORCL', 'Oracle (NYSE: ORCL) Delays 10-K Filing', 'queue'),
    ('NVDA', 'NVIDIA Corporation (NASDAQ: NVDA) today said it will delay the filing of its 10-Q', 'queue'),
    ('NVDA', 'Nvidia (NVDA), delays 10-Q', 'queue'),
    ('NVDA', 'Nvidia (NVDA.O) delays 10-Q filing', 'queue'),
    ('NVDA', "Nvidia's Mellanox unit restates results", 'queue'),
    ('NVDA', "Nvidia's China unit restates results; parent delays 10-Q", 'queue'),
    ('NVDA', 'Nvidia customer concentration cited as company delays 10-Q', 'queue'),
    ('NVDA', "Nvidia, world's most valuable company, delays 10-Q", 'queue'),
    ('NVDA', 'Nvidia Says Its Auditor Resigned From Role Effective Friday', 'queue'),
    ('NVDA', "Nvidia's auditor resigns; shares fall by 6%", 'queue'),
    ('NVDA', 'Nvidia auditor resigns from account after dispute', 'queue'),
    ('AMD', 'AMD delays 10-Q filing, report by Reuters', 'queue'),
    ('AMD', 'Advanced Micro Devices delays 10-Q filing at SEC request', 'queue'),
    ('AMD', 'AMD (NASDAQ: AMD) delays 10-Q', 'queue'),
    ('AMD', 'AMD Supplier Agreements Under Review as Company Delays 10-Q', 'queue'),
    ('MSFT', 'Microsoft delays 10-K filing, report from The Information', 'queue'),
    ('MSFT', 'Microsoft Partners With Deloitte; Delays 10-K', 'queue'),
    ('AVGO', 'Broadcom (AVGO) delays 10-K filing by one week', 'queue'),
    ('AVGO', "Broadcom's VMware unit restates results", 'queue'),
    ('ORCL', 'Oracle delays 10-K filing by a month', 'queue'),
    ('ORCL', 'Oracle delays 10-K filing by Nov. 30', 'queue'),
    ('CRWV', 'CoreWeave delays 10-Q filing by Dec. 15', 'queue'),
    ('CRWV', 'CoreWeave delays 10-Q, cites review by Deloitte', 'queue'),
    ('CRWV', 'CoreWeave, backed by Nvidia, delays 10-Q', 'queue?'),
    ('CRWV', 'CoreWeave Units Sold at Discount as Company Delays 10-Q', 'queue'),
    ('NVDA', 'Nvidia Delays 10-Q Filing After Request From SEC', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing, cites audit by Ernst & Young', 'queue'),
    ('NVDA', 'Exclusive: Nvidia to delay 10-Q, sources say', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q; report by WSJ', 'queue'),
    ('NVDA', 'Nvidia Delays 10-Q, WSJ Reports', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing until later in December', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing from Friday', 'queue'),
    ('NVDA', 'Nvidia delays 10-Q filing, blames outage at Workday', 'queue'),
]


@pytest.mark.parametrize("held,title,expected", _ATTRIBUTION_PROBE)
def test_attribution_probe(held, title, expected):
    from agents import screener
    cls = red_flag.classes(title)
    queued = (bool(cls) and screener._title_names_ticker(held, title) is not False
              and not screener._red_flag_others_named(held, title)
              and not screener._red_flag_unattributed(held, title))
    assert queued == (expected == "queue") or not cls


@pytest.mark.parametrize("title", [
    "Nvidia says Q3 10-Q delayed",
    "Nvidia falls after WSJ: 10-Q delayed",
    "Nvidia delays 10-Q; chip stocks fall at the open, AMD down 3%",
    "Nvidia unveils 96-gigabyte chip, delays 10-Q",
])
def test_review_8d612e3a_shapes_stay_pinned(title):
    from agents import screener
    assert red_flag.classes(title), title
    assert screener._red_flag_unattributed("NVDA", title) is None


@pytest.mark.parametrize("title", [
    # Verbatim from celery_screen_worker.log 12-08: plural "filings" that are not a delay,
    # and a deadline that has not been missed.
    "We Analyzed 13F Filings: 5 Most Popular AI Stocks on Wall St",
    "We Found a Use for AI: SEC Filings",
    "Nvidia Is Supposed to Submit Its 10-Q Filing by Dec. 9. Here",
    # Market-wide plurals stay out (synthetic).
    "Government shutdown delayed SEC filings for hundreds of firms",
    "Shutdown delayed SEC filings, agency says",
    "Shutdown delays SEC filings",
    "SEC filings delayed by government shutdown",
    # Review of 2b3b81db (adversarial): bare "its reports / its filings".
    "Nvidia delays its reports on Blackwell shipment progress",
    "Labor Department delays its reports on jobs and inflation; Nvidia slips",
    "Nvidia delays its filings in antitrust court case",
    "Nvidia Stock Falls As BLS Delays Its Reports During Shutdown",
    "EDGAR outage delayed SEC filings for thousands of companies, including Nvidia",
    "Nvidia ETF issuers face delayed SEC filings review amid shutdown",
    # Possessive or disclosure shapes (another filer's late disclosure about Nvidia).
    "Pelosi's delayed SEC filings show Nvidia buy",
    "Hedge funds' delayed quarterly filings show big Nvidia bets",
    "Insider's delayed SEC filings reveal Nvidia stock sales",
    "Nvidia slips as shutdown-delayed SEC filings pile up",
    "Why delayed SEC filings are a red flag: lessons for investors",
    "Delayed quarterly filings showed Berkshire trimmed Nvidia stake",
    "Shutdown has delayed SEC filings, Nvidia says in note",
    "Government shutdown has delayed SEC filings; what it means for Nvidia stock",
])
def test_plural_filings_that_are_not_one_filers_delay_do_not_match(title):
    assert "late_filing" not in red_flag.classes(title)


@pytest.mark.parametrize("title", ["Nvidia Delays Its Quarterly Filings",
                                   "Nvidia postpones its SEC filings",
                                   "Delayed quarterly filings weigh on Nvidia",
                                   "Delayed SEC filings topple Nvidia stock",
                                   "Delayed SEC filings force Nvidia to seek Nasdaq extension",
                                   "Nvidia Gets Nasdaq Notice After Delayed Quarterly Filings"])
def test_plural_filing_wordings_match(title):
    assert "late_filing" in red_flag.classes(title)


@pytest.mark.parametrize("title", [
    # Audit 2026-12-08 15:23 #2b: not filing the periodic report on time.
    "Nvidia fails to file quarterly report", "Nvidia Won't File 10-Q On Time",
    "Nvidia won’t file 10-K on time", "Nvidia Late With 10-Q",
    "Nvidia failed to timely file its 10-K", "Nvidia is unable to file the 10-Q",
    "Nvidia will not timely file its 10-Q", "Nvidia did not file 10-Q by the deadline",
    "Nvidia fails to file 10-Q on time: What's next for the stock?", "Nvidia Late With 10-Q. Time to sell?",
    "Is Nvidia in trouble? Chipmaker fails to file 10-Q", "Nvidia expects to be late with 10-K",
    "Nvidia will be late with its 10-Q",
])
def test_not_filing_on_time_wordings_match(title):
    assert red_flag.classes(title) == ["late_filing"]


@pytest.mark.parametrize("title", [
    "Investors fail to file tax returns", "Company won't file lawsuit", "Late with taxes? File now",
    "Nvidia will not file suit against rival", "Fund fails to file 13F on time",
    "Doesn't plan to file for bankruptcy", "Late with quarterly estimated taxes",
    # Review of 89da28ac: no on-time qualifier, negations, questions, subsidiaries.
    "Nvidia will not file 10-K after going private",
    "Nvidia will not file its annual report as it deregisters shares",
    "Nvidia won't file 10-Q after merger closes, delisting planned",
    "Nvidia did not file 10-K yet; due Friday", "Nvidia will not file 10-Q until after earnings call",
    "Nvidia won't file 10-K early this year",
    "Nvidia did not file a 10-Q for the stub period, and that's normal",
    "Nvidia will not file quarterly report under new SEC semiannual rule",
    "Nvidia never late with 10-K in 20 years", "Nvidia was not late with its 10-Q, CFO says",
    "Nvidia has never failed to file a 10-K on time",
    "Late on 10-K? Here's what investors should know",
    "What happens when a company fails to file its 10-K?",
    "Nvidia unit fails to file annual report with Companies House",
    "Nvidia's India arm failed to file annual report, fined by regulator",
    # Review of 09569699: reassurance wordings during a late-filing scare.
    "Nvidia won't be late with 10-K, CFO says", "Nvidia will not be late with its 10-Q",
    "Nvidia not expected to be late with 10-K", "Nvidia unlikely to be late with 10-Q, analyst says",
    "Nvidia no longer late on 10-K after filing today", "Nvidia rarely late with 10-K",
    "Nvidia no longer unable to file 10-Q after auditor signs off",
    "Why did Nvidia fail to file its 10-K?",
])
def test_file_wordings_without_the_periodic_report_do_not_match(title):
    assert "late_filing" not in red_flag.classes(title)


@pytest.mark.parametrize("title", [
    # Audit 2026-12-08 17:23 #2b: the report was filed; the event is resolving.
    "Nvidia Files 10-Q After Delay", "Nvidia finally files delayed 10-Q",
    "Nvidia submits its long-delayed 10-Q", "Nvidia filed its quarterly report after delay",
    "Nvidia completes overdue 10-K",
])
def test_a_filed_report_is_not_a_late_filing_flag(title):
    assert "late_filing" not in red_flag.classes(title)


@pytest.mark.parametrize("title", [
    "Nvidia files NT 10-Q", "NVDA filed NT 10-K (Form 12b-25, notice of late filing; SEC accession 1)",
    "Nvidia delays 10-Q filing", "Nvidia Late With 10-Q",
    # Review of 39142143: a real delay is never hidden by a filed phrase.
    "Nvidia still has not filed its delayed 10-Q", "Nvidia hasn't filed its delayed 10-Q",
    "Nvidia says it has not filed 10-Q, delays 10-Q", "Nvidia never filed 10-Q, shares halted over delayed 10-Q",
    "Nvidia not yet filed 10-Q; 10-Q delayed", "Nvidia has not filed 10-Q, delayed 10-Q now two weeks late",
    "Nvidia delays 10-Q after AMD files 10-Q", "AMD files 10-Q on time while Nvidia delays 10-Q",
    "Nvidia delays 10-Q; Dell files 10-K", "Super Micro filed its delayed 10-K; now Nvidia delays 10-Q",
    "Nvidia, which filed 10-K late last year, delays 10-Q again", "Nvidia delays 10-Q, a year after it filed 10-K late",
    "Nvidia Filed Its 10-Q Late Last Quarter. Now It's Delaying the 10-K",
    "Nvidia files 10-Q, warns 10-K will be delayed", "Nvidia files 10-K late; 10-Q delayed too",
    "Nvidia files 10-Q/A; delays 10-K", "Why Nvidia delayed its 10-Q after it filed its annual report in March",
    "Nvidia unable to file 10-Q, last filed 10-Q in August", "Nvidia files the 10-Q late notice with SEC",
    "Nvidia filed 10-Q extension request, delays 10-Q",
    "Nvidia delays 10-Q until audit committee completes the quarterly report review",
    "Nvidia delays 10-Q, says it will file once auditor completes 10-Q review",
    "If Nvidia files 10-Q late, shares could fall",
    # Delta review of c21ba60d: the notice in words, and questions.
    "Nvidia files 10-Q delay notice", "Nvidia has just filed 10-Q delay notice",
    "Nvidia files 10-Q delay notification with SEC", "Nvidia Files 10-Q Delay With SEC",
    "Nvidia files 10-Q delay request", "Nvidia files 10-Q delay extension", "Nvidia files 10-Q delayed notice",
    "Nvidia files 10-Q late-filing notice", "Nvidia files 10-Q late-filing extension",
    "Nvidia files 10-Q late filing notification", "Nvidia files 10-K late notification",
    "Nvidia submits 10-Q late-filing form", "Nvidia files 10-Q late form with SEC",
    "Nvidia filed 10-Q delay, citing audit",
    "Has Nvidia filed its delayed 10-Q?", "Has Nvidia Filed Its Delayed 10-Q Yet?",
    "Nvidia filed its delayed 10-Q? Not so fast", "Nvidia hasnt filed its delayed 10-Q",
    "Nvidia denies it filed 10-Q late",
])
def test_a_late_filing_notice_or_delay_still_matches(title):
    assert "late_filing" in red_flag.classes(title)


def test_a_filed_report_keeps_other_classes():
    assert red_flag.classes("Nvidia files 10-Q late, discloses material weakness") == ["internal_controls"]


@pytest.mark.parametrize("title", [
    # Audit 2026-12-08 19:23 #2b: standard wordings of the event.
    "NVIDIA Receives Nasdaq Notice Regarding Late Filing of Form 10-Q",
    "Nvidia receives notice regarding late filing of annual report on Form 10-K",
    "Nvidia Files Notification of Late Filing", "Nvidia needs more time to file 10-Q",
    "Nvidia Won't File 10-Q Before Deadline", "Nvidia pushes back quarterly report",
    "Nvidia misses SEC deadline", "Nvidia Will Not Meet 10-Q Deadline",
    "Nvidia Seeks Extension For 10-Q Filing", "Nvidia gets SEC extension on quarterly report",
])
def test_standard_late_filing_wordings_match(title):
    assert red_flag.classes(title) == ["late_filing"]


@pytest.mark.parametrize("title", [
    "Nvidia will meet 10-Q deadline, CFO says", "Nvidia does not need more time to file 10-Q",
    "Nvidia never missed an SEC deadline", "Will Nvidia seek extension for 10-Q?",
    "Nvidia did not push back quarterly report", "Penalties for late filing? What to know",
    "SEC extends deadline for comment letters", "Nvidia seeks extension for tax filing",
    "Congress pushes back budget report", "Nvidia regains compliance after late filing of Form 10-Q",
])
def test_standard_wording_lookalikes_do_not_match(title):
    assert "late_filing" not in red_flag.classes(title)


@pytest.mark.parametrize("title", [
    # Review of bd49a4fe: resolved and non-periodic "SEC deadline" titles.
    "Nvidia files 10-Q after missing SEC deadline", "Nvidia files 10-Q a day after missing SEC deadline",
    "Nvidia files 10-Q following Notification of Late Filing",
    "Nvidia files 10-Q after getting extension for quarterly report",
    "Nvidia files 10-Q after pushing back quarterly report", "Nvidia avoids missing SEC deadline",
    "Nvidia regains compliance after its late filing of Form 10-Q",
    "Nvidia regains compliance following the late filing of Form 10-Q",
    "Nvidia Regains Compliance With Nasdaq; Late Filing of Form 10-Q Cured",
    "Nvidia resolves late filing of 10-Q", "No late filing of 10-Q, Nvidia says",
    "Nvidia misses SEC deadline to respond to comment letter", "Tesla misses SEC deadline for proxy statement",
    "Nvidia will not meet SEC deadline for climate disclosure rule", "SEC fee for the late filing of Form 10-Q",
])
def test_resolved_and_non_periodic_deadline_titles_do_not_match(title):
    assert "late_filing" not in red_flag.classes(title)


@pytest.mark.parametrize("title", [
    "NVIDIA Receives Nasdaq Notice Regarding Late Filing of Quarterly Report on Form 10-Q",
    "Nvidia misses SEC deadline for 10-Q", "Nvidia misses SEC deadline to file quarterly report",
    "Nvidia misses SEC deadline in blow to investors", "Nvidia will not meet SEC deadline for annual report",
    "Nvidia files 10-K after Super Micro delays 10-Q", "AMD files 10-Q; Nvidia misses SEC deadline",
    "Nvidia files annual report but pushes back 10-Q", "Nvidia files 10-K late, now will not meet 10-Q deadline",
    "Nvidia has filed its 10-K but needs more time to file 10-Q",
])
def test_real_events_beside_a_filed_phrase_still_match(title):
    assert "late_filing" in red_flag.classes(title)


@pytest.mark.parametrize("title", [
    # Delta review of 1aafe4c9: a new event after a conjunction, and real
    # "SEC deadline" objects.
    "Nvidia files 10-K after delay but misses SEC deadline for 10-Q",
    "Nvidia files 10-K after missing deadline and now delays 10-Q",
    "Nvidia files 10-K following extension but needs more time to file 10-Q",
    "Nvidia files 10-K after delay as it pushes back 10-Q", "Nvidia files 10-K after delay while 10-Q delayed",
    "Nvidia files annual report after getting extension and will not meet 10-Q deadline",
    "Nvidia files 10-K after delaying it twice and now seeks extension for 10-Q",
    "Nvidia files 10-Q after delay as AMD delays 10-K",
    "Nvidia misses SEC deadline for third-quarter report", "Nvidia misses SEC deadline for Q3 report",
    "Nvidia misses SEC deadline for financial report", "Nvidia misses SEC deadline for second time",
    "Nvidia misses SEC deadline on Tuesday", "Nvidia misses SEC deadline to submit 10-Q",
])
def test_conjoined_events_and_report_deadlines_match(title):
    assert "late_filing" in red_flag.classes(title)


@pytest.mark.parametrize("title", [
    "Nvidia misses SEC deadline for annual meeting proxy", "Nvidia misses SEC deadline for filing proxy statement",
    "Nvidia misses SEC deadline on quarterly 13F", "Coinbase won't meet SEC deadline in Wells notice response",
])
def test_non_periodic_sec_deadlines_do_not_match(title):
    assert "late_filing" not in red_flag.classes(title)
