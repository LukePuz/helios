"""FRED: one retry after a 5xx, installed from outside ingestion/macro.py so
brief_template_full_sha is unchanged (audit 2026-12-11 19:20 #2)."""
from unittest.mock import MagicMock, patch

import pytest
import requests

from ingestion import fred_retry, macro


def _resp(status=200, obs=None):
    r = MagicMock()
    r.status_code = status
    if status >= 400:
        err = requests.HTTPError(f"{status} Server Error")
        err.response = MagicMock(status_code=status)
        r.raise_for_status.side_effect = err
    r.json.return_value = {"observations": obs or []}
    return r


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(macro, "FRED_API_KEY", "k")
    monkeypatch.setattr(macro, "requests", requests)
    monkeypatch.setattr(macro, "get_macro_snapshot", macro.get_macro_snapshot)
    monkeypatch.setattr(fred_retry, "_RETRY_DELAY_S", 0)
    fred_retry._budget.left = None
    assert fred_retry.install() is True
    assert fred_retry.install() is True            # idempotent
    assert not isinstance(macro.requests._real, fred_retry._RetryingRequests)
    yield
    fred_retry._budget.left = None


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_5xx_is_retried_once_and_the_second_answer_is_used(installed, status):
    with patch("requests.get", side_effect=[_resp(status), _resp(obs=[{"value": "17"}])]) as g:
        assert macro._fetch_series("VIXCLS") == [{"value": "17"}]
    assert g.call_count == 2


def test_two_5xx_give_up_after_one_retry(installed):
    with patch("requests.get", side_effect=[_resp(500), _resp(500), _resp(obs=[{"value": "1"}])]) as g:
        assert macro._fetch_series("VIXCLS") == []
    assert g.call_count == 2


def test_4xx_and_timeouts_are_not_retried(installed):
    with patch("requests.get", side_effect=[_resp(400), _resp(obs=[{"value": "1"}])]) as g:
        assert macro._fetch_series("VIXCLS") == []
    assert g.call_count == 1
    with patch("requests.get", side_effect=requests.ReadTimeout("t")) as g:
        assert macro._fetch_series("VIXCLS") == []
    assert g.call_count == 1


def test_a_failed_retry_keeps_the_first_answer(installed):
    with patch("requests.get", side_effect=[_resp(500), requests.ReadTimeout("t")]) as g:
        assert macro._fetch_series("VIXCLS") == []
    assert g.call_count == 2


def test_other_urls_pass_through(installed):
    with patch("requests.get", return_value=_resp(500)) as g:
        macro.requests.get("https://example.invalid/x")
    assert g.call_count == 1
    assert macro.requests.HTTPError is requests.HTTPError


def test_a_snapshot_spends_at_most_its_retry_budget(installed):
    with patch("requests.get", return_value=_resp(500)) as g:
        snap = macro.get_macro_snapshot()
    assert g.call_count == len(macro.SERIES) + fred_retry._SNAPSHOT_RETRIES
    assert all((v or {}).get("value") is None for v in snap.values())
    assert fred_retry._budget.left is None


def test_install_never_raises(monkeypatch):
    monkeypatch.setattr(macro, "requests", requests)
    monkeypatch.delattr(macro, "FRED_BASE")
    assert fred_retry.install() is False
    assert macro.requests is requests


def test_macro_source_is_not_edited_for_the_retry():
    import inspect
    assert "retry" not in inspect.getsource(macro).lower()
