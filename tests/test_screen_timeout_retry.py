"""The 7B screen's fallback cause and the default-off timeout retry (audit
2026-11-26-1253 #3). Record: provenance.fallback_cause / fallback_host /
fallback_error / fallback_elapsed_s beside the unchanged fallback_reason, and
trigger.screener_fallback_cause on a screened-in fallback item. Switch:
config.SCREEN_7B_TIMEOUT_RETRY (False): on, tasks.screen_event retries the
screen once on a 7B read timeout before the keyword fallback, and the retried
screen records fallback_after_retry. Off, the task is as it was. Synthetic
data."""
import contextvars
import pathlib
from unittest.mock import MagicMock, patch

import pytest
import requests

import config
import tasks
from agents import analyst, screener

EVENT = {"ticker": "ASML", "source": "google_news", "type": "news",
         "title": "Netherlands will ask Washington not to enforce MATCH Act", "text": "x"}
CPU, MAIN = screener.OLLAMA_CPU_HOST, screener.OLLAMA_HOST
OK_REPLY = '{"relevant": false, "urgency": "eod", "reason": "policy talk", "new_fact": false}'


def _post(*outcomes):
    """A _post_generate stand-in: each call takes the next outcome (an
    exception to raise, or a reply string)."""
    seq = list(outcomes)

    def fake(host, prompt):
        out = seq.pop(0)
        if isinstance(out, Exception):
            raise out
        return out
    return fake


def _screen(*outcomes, event=None, retry_ok=False):
    tok = screener._TIMEOUT_RETRY_OK.set(retry_ok)
    try:
        with patch("agents.screener._post_generate", side_effect=_post(*outcomes)), \
                patch("agents.screener._note_keyword_fallback") as note, patch("feed.emit"), \
                patch("db.get_position_stop", return_value=None):
            return screener.screen(dict(event or EVENT)), note
    finally:
        screener._TIMEOUT_RETRY_OK.reset(tok)


# ---- how _call_ollama ended ----

@pytest.mark.parametrize("outcomes, cause, host, error", [
    ([requests.exceptions.ReadTimeout("read timed out")], "read_timeout", CPU, "ReadTimeout"),
    ([requests.exceptions.ConnectionError("refused"), requests.exceptions.ReadTimeout("t")],
     "read_timeout", MAIN, "ReadTimeout"),
    ([requests.exceptions.ConnectionError("refused"), requests.exceptions.ConnectionError("refused")],
     "connection_refused_all", None, None),
    ([requests.exceptions.HTTPError("500")], "http_error", CPU, "HTTPError"),
    ([ValueError("not json")], "bad_response", CPU, "ValueError"),
    ([RuntimeError("x")], "other_error", CPU, "RuntimeError"),
    ([OK_REPLY], None, CPU, None),
])
def test_the_call_record(outcomes, cause, host, error):
    with patch("agents.screener._post_generate", side_effect=_post(*outcomes)):
        raw = screener._call_ollama("p")
    rec = screener._take_call_record()
    assert (raw is None) is (cause is not None)
    assert rec["cause"] == cause and rec["host"] == host and rec["error"] == error
    assert isinstance(rec["elapsed_s"], float) and rec["elapsed_s"] >= 0
    assert screener._take_call_record() is None          # cleared as read


def test_connect_timeout_still_tries_the_next_host():
    """A connect timeout is a ConnectionError in requests: next host, as before."""
    with patch("agents.screener._post_generate",
               side_effect=_post(requests.exceptions.ConnectTimeout("c"), OK_REPLY)) as post:
        assert screener._call_ollama("p") == OK_REPLY
    assert [c.args[0] for c in post.call_args_list] == [CPU, MAIN]


# ---- the record on the screen ----

def test_a_read_timeout_falls_back_and_records_its_cause():
    r, note = _screen(requests.exceptions.ReadTimeout("read timed out"))
    p = r["provenance"]
    assert p["fallback_reason"] == "ollama_unavailable"        # unchanged
    assert p["fallback_cause"] == "read_timeout" and p["fallback_host"] == CPU
    assert p["fallback_error"] == "ReadTimeout" and isinstance(p["fallback_elapsed_s"], float)
    assert r["model_used"] == "keyword_fallback"
    note.assert_called_once_with("ollama_unavailable")
    assert "fallback_after_retry" not in p


@pytest.mark.parametrize("reply, reason", [("no json here", "no_json"),
                                           ('{"relevant": tru}', "invalid_json")])
def test_a_bad_reply_records_the_reason_as_its_cause(reply, reason):
    p = _screen(reply)[0]["provenance"]
    assert p["fallback_reason"] == reason and p["fallback_cause"] == reason
    assert p["fallback_host"] == CPU and p["fallback_error"] is None


def test_every_host_refused():
    p = _screen(requests.exceptions.ConnectionError("r"),
                requests.exceptions.ConnectionError("r"))[0]["provenance"]
    assert p["fallback_cause"] == "connection_refused_all" and p["fallback_host"] is None


def test_a_7b_reply_has_no_cause_keys():
    p = _screen(OK_REPLY)[0]["provenance"]
    assert not {"fallback_reason", "fallback_cause", "fallback_host", "fallback_error",
                "fallback_elapsed_s", "fallback_after_retry"} & set(p)


def test_without_a_call_record_the_cause_is_unrecorded():
    with patch("agents.screener._call_ollama", return_value=None), \
            patch("agents.screener._note_keyword_fallback"), patch("feed.emit"), \
            patch("db.get_position_stop", return_value=None):
        p = screener.screen(dict(EVENT))["provenance"]
    assert p["fallback_reason"] == "ollama_unavailable" and p["fallback_cause"] == "unrecorded"
    assert p["fallback_host"] is None and p["fallback_elapsed_s"] is None


def test_the_cause_does_not_leak_into_the_next_screen():
    _screen(requests.exceptions.ReadTimeout("t"))
    with patch("agents.screener._call_ollama", return_value=None), \
            patch("agents.screener._note_keyword_fallback"), patch("feed.emit"), \
            patch("db.get_position_stop", return_value=None):
        assert screener.screen(dict(EVENT))["provenance"]["fallback_cause"] == "unrecorded"


def test_a_screened_in_fallback_item_carries_the_cause_on_its_trigger():
    import inspect
    from agents import crew
    src = inspect.getsource(crew)
    assert 'trigger["screener_fallback_cause"] = sprov.get("fallback_cause")' in src


# ---- the screen's retry hook ----

def test_with_retry_allowed_a_read_timeout_raises_and_does_not_count_a_fallback():
    tok = screener._TIMEOUT_RETRY_OK.set(True)
    try:
        with patch("agents.screener._post_generate",
                   side_effect=_post(requests.exceptions.ReadTimeout("t"))), \
                patch("agents.screener._note_keyword_fallback") as note, patch("feed.emit"), \
                patch("db.get_position_stop", return_value=None):
            with pytest.raises(screener.ScreenTimeoutRetry) as ei:
                screener.screen(dict(EVENT))
    finally:
        screener._TIMEOUT_RETRY_OK.reset(tok)
    assert ei.value.call["cause"] == "read_timeout" and ei.value.call["host"] == CPU
    note.assert_not_called()


@pytest.mark.parametrize("outcomes", [
    [requests.exceptions.ConnectionError("r"), requests.exceptions.ConnectionError("r")],
    [requests.exceptions.HTTPError("500")], ["no json here"]])
def test_with_retry_allowed_other_failures_still_fall_back(outcomes):
    r, note = _screen(*outcomes, retry_ok=True)
    assert r["model_used"] == "keyword_fallback" and note.called


@pytest.mark.parametrize("outcome, after", [(requests.exceptions.ReadTimeout("t"), True),
                                            (OK_REPLY, False)])
def test_the_retried_screen_records_fallback_after_retry(outcome, after):
    ev = {**EVENT, screener.TIMEOUT_RETRIED_KEY: True}
    p = _screen(outcome, event=ev)[0]["provenance"]
    assert p["fallback_after_retry"] is after


def test_retry_is_not_allowed_by_default():
    assert screener._TIMEOUT_RETRY_OK.get() is False
    assert contextvars.copy_context().run(screener._TIMEOUT_RETRY_OK.get) is False


# ---- tasks.screen_event ----

class _Retry(Exception):
    pass


def _run_task(event, *, on, retries=0, screen=None):
    """tasks.screen_event.run with screen_event_only replaced; returns
    (screen mock, retry mock, apply_async mock, the contextvar each screen saw)."""
    seen = []

    def fake_screen(ev):
        seen.append(screener._TIMEOUT_RETRY_OK.get())
        return screen(ev) if screen else {"relevant": True}
    scr = MagicMock(side_effect=fake_screen)
    retry = MagicMock(side_effect=_Retry("retry"))
    with patch.object(config, "SCREEN_7B_TIMEOUT_RETRY", on), \
            patch("agents.crew.screen_event_only", scr), \
            patch("tasks._held_tickers", return_value=set()), \
            patch.object(tasks.screen_event, "retry", retry), \
            patch.object(tasks.deep_analyze_event, "apply_async") as send:
        tasks.screen_event.push_request(retries=retries)
        try:
            try:
                tasks.screen_event.run(event)
            except _Retry:
                pass
        finally:
            tasks.screen_event.pop_request()
    return scr, retry, send, seen


def _timeout(ev):
    raise screener.ScreenTimeoutRetry({"cause": "read_timeout", "host": CPU})


def test_off_the_task_is_unchanged():
    ev = dict(EVENT)
    scr, retry, send, seen = _run_task(ev, on=False)
    scr.assert_called_once_with(ev)
    assert scr.call_args.args[0] is ev and seen == [False]
    retry.assert_not_called()
    sent = send.call_args.kwargs["args"][0]
    assert set(sent) == set(EVENT) | {"_llm_enqueued_at"}


def test_off_a_fallback_result_goes_on_as_before():
    """Off, the screen is never told it may retry, so a timeout's fallback
    result is what the task dispatches."""
    scr, retry, send, seen = _run_task(dict(EVENT), on=False,
                                       screen=lambda ev: {"relevant": True, "model_used": "keyword_fallback"})
    assert seen == [False] and not retry.called and send.called


def test_on_a_read_timeout_retries_once_with_the_key():
    scr, retry, send, seen = _run_task(dict(EVENT), on=True, screen=_timeout)
    assert seen == [True] and not send.called
    kw = retry.call_args.kwargs
    assert kw["countdown"] == config.SCREEN_7B_TIMEOUT_RETRY_COUNTDOWN_S == 60
    assert kw["args"] == [{**EVENT, screener.TIMEOUT_RETRIED_KEY: True}]
    assert "exc" not in kw
    assert screener._TIMEOUT_RETRY_OK.get() is False              # reset after the call


def test_on_the_retried_attempt_may_not_retry_again():
    ev = {**EVENT, screener.TIMEOUT_RETRIED_KEY: True}
    scr, retry, send, seen = _run_task(ev, on=True, retries=1)
    assert seen == [False] and not retry.called and send.called


def test_on_with_the_retry_budget_spent_it_falls_back():
    scr, retry, send, seen = _run_task(dict(EVENT), on=True, retries=1)
    assert seen == [False] and not retry.called


def test_on_a_pass_goes_on_as_before():
    scr, retry, send, seen = _run_task(dict(EVENT), on=True)
    assert seen == [True] and not retry.called
    assert set(send.call_args.kwargs["args"][0]) == set(EVENT) | {"_llm_enqueued_at"}


def test_on_other_errors_keep_the_old_retry():
    def boom(ev):
        raise RuntimeError("db down")
    scr, retry, send, seen = _run_task(dict(EVENT), on=True, screen=boom)
    kw = retry.call_args.kwargs
    assert isinstance(kw["exc"], RuntimeError) and kw["countdown"] == 60 and "args" not in kw


def test_retry_ok_rules():
    task = MagicMock(max_retries=1)
    task.request.retries = 0
    with patch.object(config, "SCREEN_7B_TIMEOUT_RETRY", False):
        assert tasks._screen_timeout_retry_ok(task, dict(EVENT)) is False
    with patch.object(config, "SCREEN_7B_TIMEOUT_RETRY", True):
        assert tasks._screen_timeout_retry_ok(task, dict(EVENT)) is True
        assert tasks._screen_timeout_retry_ok(task, {**EVENT, screener.TIMEOUT_RETRIED_KEY: True}) is False
        task.request.retries = 1
        assert tasks._screen_timeout_retry_ok(task, dict(EVENT)) is False


# ---- shipped values, registry, shas ----

def test_shipped_off():
    src = pathlib.Path(config.__file__).read_text()
    assert "SCREEN_7B_TIMEOUT_RETRY = False\n" in src
    assert "SCREEN_7B_TIMEOUT_RETRY_COUNTDOWN_S = 60\n" in src


def test_the_new_keys_are_not_in_env_sha():
    import config_env
    names = config_env.env_names(pathlib.Path(config.__file__).read_text())
    assert "SCREEN_7B_TIMEOUT_RETRY" not in names
    assert "SCREEN_7B_TIMEOUT_RETRY_COUNTDOWN_S" not in names


def test_the_registry_stage():
    import importlib.util
    path = pathlib.Path(tasks.__file__).resolve().parent / "scripts" / "shadow_registry_check.py"
    spec = importlib.util.spec_from_file_location("shadow_registry_fallback_cause", path)
    reg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reg)
    st = {s["stage"]: s for s in reg.STAGES}["screen_fallback_cause"]
    assert st["switch"] is None and st["expect_rows"] == "conditional"
    assert st["trigger"] == ("signals", "signal = 'SCREENED_OUT' AND provenance ? 'fallback_reason'")
    assert st["sources"] == (("signals", "provenance ? 'fallback_cause'"),)
    assert reg.writer_present(str(path.parent.parent), st["writer"]) is True


def test_the_screener_prompt_is_unchanged():
    """The screener's prompt_template_sha: ee4bf82515e1 on all 796 SCREENED_OUT
    rows since the 2026-11-26 05:00:10 start (read-only count, 13:14 ET)."""
    import hashlib
    assert hashlib.sha256(screener._SCREENER_PROMPT.encode()).hexdigest()[:12] == "ee4bf82515e1"


def test_template_shas_unchanged():
    assert analyst._template_shas() == {
        "prompt_template_sha": "20741dbf0d97", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "9ff2d21497b2", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}
