"""Deferred buys run one at a time (tasks._take_deferred_buy_turn,
config.DEFERRED_BUY_SPACING_S): buys that all come due at the open must not
size on the same cash and caps at once. The fake Redis of conftest."""
from unittest.mock import MagicMock, patch

import pytest

import stop_lock
import tasks

KEY = tasks._DEFERRED_BUY_TURN_KEY
turns = pytest.mark.switches(DEFERRED_BUY_SPACING_S=45)


def _run(approval_id, result=True, *attempts):
    inner, again = MagicMock(return_value=result), MagicMock()
    if isinstance(result, Exception):
        inner.side_effect = result
    with patch.object(tasks, "_retry_deferred_entry", inner), \
         patch.object(tasks.retry_deferred_entry, "apply_async", again):
        try:
            tasks.retry_deferred_entry.run(approval_id, *attempts)
        except type(result) if isinstance(result, Exception) else ():
            pass
    return inner, again


def _clock(seconds):
    type(stop_lock._redis()).clock += seconds


@turns
def test_after_a_buy_the_next_one_waits_for_the_account_to_show_it():
    inner, again = _run(1)
    assert inner.call_args.args == (1, 1, 1, 1) and not again.called
    inner, again = _run(2, True, 3, 2, 4)
    assert not inner.called
    assert again.call_args.kwargs == {"args": [2, 3, 2, 4], "queue": "ops",
                                      "countdown": tasks._DEFERRED_BUY_WAIT_S}
    _clock(44)
    assert not _run(2)[0].called
    _clock(2)
    assert _run(2)[0].called


@turns
@pytest.mark.parametrize("result", [None, False, RuntimeError("x")])
def test_a_retry_that_bought_nothing_gives_the_turn_up_at_once(result):
    _run(1, result)
    assert _run(2)[0].called


@turns
def test_only_the_holder_gives_the_turn_up():
    stop_lock._redis().set(KEY, "9", ex=300)
    tasks._end_deferred_buy_turn(1, False)
    assert stop_lock._redis().get(KEY) == b"9"


@turns
def test_a_crashed_holder_frees_the_turn_by_expiry():
    assert tasks._take_deferred_buy_turn(1) is True and tasks._take_deferred_buy_turn(2) is False
    _clock(tasks._DEFERRED_BUY_TURN_TTL_S + 1)
    assert tasks._take_deferred_buy_turn(2) is True


@turns
def test_an_unreadable_redis_or_a_failed_put_back_runs_as_before(monkeypatch):
    def down():
        raise ConnectionError("down")
    stop_lock._redis().set(KEY, "9", ex=300)
    inner = MagicMock(return_value=True)
    with patch.object(tasks, "_retry_deferred_entry", inner), \
         patch.object(tasks.retry_deferred_entry, "apply_async", side_effect=ConnectionError("down")):
        tasks.retry_deferred_entry.run(1)
    assert inner.called and stop_lock._redis().get(KEY) == b"9"
    monkeypatch.setattr(stop_lock, "_redis", down)
    assert _run(1)[0].called


@pytest.mark.switches(DEFERRED_BUY_SPACING_S=0)
def test_zero_spacing_takes_no_turn():
    assert tasks._take_deferred_buy_turn(1) is None
    _run(1)
    assert _run(2)[0].called and stop_lock._redis().get(KEY) is None
