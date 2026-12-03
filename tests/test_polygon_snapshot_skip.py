"""crew._get_price skips its Polygon snapshot step after this process got a
403 NOT_AUTHORIZED from it (polygon_stream._ENTITLEMENT_BLOCKED), until a
restart. The returned price and price_info are the same as without the skip;
only the round trip goes. A timeout or other error doesn't skip; a success
uses the snapshot as before. The 403 is still logged once per process. No
network, broker or DB."""
import logging
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
import requests

from agents import crew
from ingestion import polygon_stream

QUOTE = {"NVDA": {"mid": 100.0, "is_stale": True, "bar_time": "2026-11-24", "bar_time_utc": None,
                  "price_source": "daily_fallback"}}


def _http_error(status, text):
    resp = MagicMock()
    resp.status_code = status
    resp.text = text
    return requests.exceptions.HTTPError(response=resp)


NOT_AUTHORIZED = '{"status":"NOT_AUTHORIZED","message":"You are not entitled to this data."}'


def _prices(n, get_side_effect=None, get_json=None, skip=True, monkeypatch=None):
    """n _get_price calls through the real polygon_stream.get_snapshot over a
    mocked requests.get; returns [(price, info)] and the requests mock."""
    import config
    if monkeypatch is not None:
        monkeypatch.setattr(config, "POLYGON_SNAPSHOT_SKIP_AFTER_403", skip)
    out = []
    with ExitStack() as st:
        st.enter_context(patch("market_data.get_session_quote", return_value=None))
        st.enter_context(patch("market_data.get_latest_quotes", return_value=QUOTE))
        st.enter_context(patch("ingestion.polygon_stream.API_KEY", "k"))
        st.enter_context(patch("market_data.is_market_hours", return_value=True))
        get = st.enter_context(patch("ingestion.polygon_stream.requests.get"))
        if get_side_effect is not None:
            get.return_value.raise_for_status.side_effect = get_side_effect
        if get_json is not None:
            get.return_value.raise_for_status.side_effect = None
            get.return_value.json.return_value = get_json
        for _ in range(n):
            info = {}
            out.append((crew._get_price("NVDA", None, info=info), info))
    return out, get


def test_403_then_skip_gives_the_same_price_and_info(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="ingestion.polygon_stream")
    on, get_on = _prices(3, _http_error(403, NOT_AUTHORIZED), monkeypatch=monkeypatch)
    assert get_on.call_count == 1          # the first call only
    assert crew._POLYGON_SNAPSHOT_TEMPLATE in polygon_stream._ENTITLEMENT_BLOCKED
    warns = [r for r in caplog.records if "doesn't include" in r.getMessage()]
    assert len(warns) == 1                 # the once-per-process line is kept
    monkeypatch.setattr(polygon_stream, "_ENTITLEMENT_BLOCKED", set())
    off, get_off = _prices(3, _http_error(403, NOT_AUTHORIZED), skip=False, monkeypatch=monkeypatch)
    assert get_off.call_count == 3
    assert on == off
    assert on[0][0] == 100.0 and on[0][1]["source"] == "latest_quote"
    assert on[0][1]["quote_price_source"] == "daily_fallback"


@pytest.mark.parametrize("err", [requests.exceptions.Timeout("slow"),
                                 _http_error(500, "server error"),
                                 _http_error(403, '{"status":"FORBIDDEN"}'),
                                 _http_error(429, "too many")])
def test_other_errors_never_skip(monkeypatch, err):
    if isinstance(err, requests.exceptions.Timeout):
        out, get = [], None
        import config
        monkeypatch.setattr(config, "POLYGON_SNAPSHOT_SKIP_AFTER_403", True)
        with patch("market_data.get_session_quote", return_value=None), \
             patch("market_data.get_latest_quotes", return_value=QUOTE), \
             patch("ingestion.polygon_stream.API_KEY", "k"), \
             patch("ingestion.polygon_stream.requests.get", side_effect=err) as get:
            for _ in range(3):
                info = {}
                out.append((crew._get_price("NVDA", None, info=info), info))
    else:
        out, get = _prices(3, err, monkeypatch=monkeypatch)
    assert get.call_count == 3
    assert not polygon_stream._ENTITLEMENT_BLOCKED
    assert {o[1]["source"] for o in out} == {"latest_quote"} and {o[0] for o in out} == {100.0}


def test_a_snapshot_success_is_used_as_before(monkeypatch):
    out, get = _prices(2, get_json={"ticker": {"lastTrade": {"p": 101.5}, "day": {}, "prevDay": {}}},
                       monkeypatch=monkeypatch)
    assert get.call_count == 2
    assert [o[0] for o in out] == [101.5, 101.5]
    assert {o[1]["source"] for o in out} == {"polygon_snapshot"}


def test_a_restart_tries_the_endpoint_again(monkeypatch):
    _prices(2, _http_error(403, NOT_AUTHORIZED), monkeypatch=monkeypatch)
    monkeypatch.setattr(polygon_stream, "_ENTITLEMENT_BLOCKED", set())   # a new process
    _, get = _prices(2, _http_error(403, NOT_AUTHORIZED), monkeypatch=monkeypatch)
    assert get.call_count == 1


def test_a_blocked_set_that_raises_means_no_skip(monkeypatch):
    class Boom:
        def __contains__(self, item):
            raise RuntimeError("set")
    monkeypatch.setattr(polygon_stream, "_ENTITLEMENT_BLOCKED", Boom())
    assert crew._polygon_snapshot_blocked() is False


def test_switch_off_never_skips(monkeypatch):
    import config
    polygon_stream._ENTITLEMENT_BLOCKED.add(crew._POLYGON_SNAPSHOT_TEMPLATE)
    monkeypatch.setattr(config, "POLYGON_SNAPSHOT_SKIP_AFTER_403", False)
    assert crew._polygon_snapshot_blocked() is False
    monkeypatch.setattr(config, "POLYGON_SNAPSHOT_SKIP_AFTER_403", True)
    assert crew._polygon_snapshot_blocked() is True


def test_the_template_matches_get_snapshot():
    import inspect
    src = inspect.getsource(polygon_stream.get_snapshot)
    assert f'"{crew._POLYGON_SNAPSHOT_TEMPLATE}/{{ticker}}"' in src.replace("f\"", "\"")


def test_crew_is_not_a_brief_module():
    from agents import analyst
    assert "agents.crew" not in analyst._BRIEF_MODULES
