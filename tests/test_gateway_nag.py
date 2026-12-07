"""deploy/gateway_nag.py: page every run while the IBKR API port is closed
(after one grace run), then one "approved" message. No network."""
import importlib.util
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "deploy", "gateway_nag.py")
_spec = importlib.util.spec_from_file_location("gateway_nag", _P)
G = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(G)

T0 = datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_loader_log_level():
    # main() quiets the knowledge_loader logger; keep that out of other tests.
    import logging
    lg = logging.getLogger("knowledge_loader")
    before = lg.level
    yield
    lg.setLevel(before)


def test_first_closed_run_is_a_grace_run():
    msg, st = G.decide(False, True, {}, T0)
    assert msg is None and st == {"down_since": T0.isoformat(), "pages": 0}


def test_pages_every_later_run_then_one_approved_message():
    st = {"down_since": T0.isoformat(), "pages": 0}
    for n in (1, 2, 3):
        msg, st = G.decide(False, True, st, T0 + timedelta(minutes=2 * n))
        assert msg and f"Page {n};" in msg and "IB Key" in msg
    msg, st = G.decide(True, True, st, T0 + timedelta(minutes=10))
    assert "approved" in msg and "3 pages" in msg and "10 min" in msg and st == {}
    msg, st = G.decide(True, True, st, T0 + timedelta(minutes=12))
    assert msg is None and st == {}


def test_a_short_blip_sends_nothing():
    msg, st = G.decide(False, True, {}, T0)
    msg, st = G.decide(True, True, st, T0 + timedelta(minutes=2))
    assert msg is None and st == {}


def test_stopped_service_says_so():
    msg, _ = G.decide(False, False, {"down_since": T0.isoformat(), "pages": 0}, T0)
    assert "STOPPED" in msg


def test_state_round_trip_and_bad_file(tmp_path):
    p = tmp_path / "s.json"
    assert G._load(p) == {}
    G._save({"pages": 2}, p)
    assert G._load(p) == {"pages": 2}
    p.write_text("{not json")
    assert G._load(p) == {}


def test_ntfy_only_when_configured(monkeypatch):
    monkeypatch.delenv("NTFY_URL", raising=False)
    assert G._ntfy("x", "t") is False
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example/topic")
    with patch("requests.post", return_value=MagicMock(ok=True)) as post:
        assert G._ntfy("x", "t") is True
    assert post.call_args.kwargs["headers"]["Priority"] == "high"


def test_main_never_raises_and_sends_through_the_watchdog(monkeypatch, tmp_path):
    wd = MagicMock()
    wd._gateway_service_name.return_value = "ibc-live.service"
    wd._ibkr_port_reachable.return_value = False
    wd._service_is_active.return_value = True
    monkeypatch.setitem(__import__("sys").modules, "watchdog", wd)
    monkeypatch.setattr(G, "STATE", tmp_path / "s.json")
    monkeypatch.setattr(G, "_load", lambda: {"down_since": T0.isoformat(), "pages": 0})
    saved = {}
    monkeypatch.setattr(G, "_save", lambda s: saved.update(s))
    monkeypatch.delenv("NTFY_URL", raising=False)
    assert G.main() == 0
    wd._send_telegram.assert_called_once()
    assert saved["pages"] == 1


def test_off_marker_silences_and_clears(monkeypatch, tmp_path):
    marker = tmp_path / ".gateway_nag_off"
    marker.write_text("")
    monkeypatch.setattr(G, "OFF_MARKER", marker)
    saved = {}
    monkeypatch.setattr(G, "_save", lambda s: saved.update(s) or saved.setdefault("_called", True))
    wd = MagicMock()
    monkeypatch.setitem(__import__("sys").modules, "watchdog", wd)
    assert G.main() == 0
    wd._send_telegram.assert_not_called()
    assert saved.get("_called") is True and "pages" not in saved


def _main_with(monkeypatch, tmp_path, telegram_ok, state):
    wd = MagicMock()
    wd._gateway_service_name.return_value = "ibc-live.service"
    wd._ibkr_port_reachable.return_value = False
    wd._service_is_active.return_value = True
    wd._send_telegram.return_value = telegram_ok
    monkeypatch.setitem(__import__("sys").modules, "watchdog", wd)
    monkeypatch.setattr(G, "OFF_MARKER", tmp_path / "absent")
    monkeypatch.setattr(G, "_load", lambda: dict(state))
    saved = {}
    monkeypatch.setattr(G, "_save", lambda s: saved.update(s))
    monkeypatch.delenv("NTFY_URL", raising=False)
    G.main()
    return saved


def test_last_page_only_on_a_delivered_page(monkeypatch, tmp_path):
    st = {"down_since": T0.isoformat(), "pages": 0}
    ok = _main_with(monkeypatch, tmp_path, True, st)
    assert ok["last_page"] == ok["attempt_at"]
    failed = _main_with(monkeypatch, tmp_path, False, dict(st, last_page=T0.isoformat()))
    assert "last_page" not in failed and failed["pages"] == 1


def test_a_stale_off_marker_is_ignored(monkeypatch, tmp_path):
    import time
    marker = tmp_path / ".gateway_nag_off"
    marker.write_text("")
    monkeypatch.setattr(G, "OFF_MARKER", marker)
    assert G._marker_active() is True
    old = time.time() - (G.OFF_MARKER_MAX_DAYS + 1) * 86400
    os.utime(marker, (old, old))
    assert G._marker_active() is False


def test_main_quiets_the_watchlist_warning(monkeypatch, tmp_path):
    import logging
    lg = logging.getLogger("knowledge_loader")
    before = lg.level
    lg.setLevel(logging.NOTSET)
    try:
        _main_with(monkeypatch, tmp_path, True, {})
        assert lg.level == logging.ERROR
    finally:
        lg.setLevel(before)
