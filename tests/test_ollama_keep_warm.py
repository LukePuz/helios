"""Keep the analyst model warm (tasks.ollama_keep_warm, config
OLLAMA_KEEP_WARM_ENABLED): a load-only /api/generate with the analyst's own
model and options and a keep_alive, sent only while /api/ps shows that model
loaded at the analyst's context, so it never loads or reloads a model; and
scripts/ollama_reload_readout.py, which counts loads from journalctl."""
import importlib.util
import inspect
import os
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

import config
import tasks
from agents import analyst

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "ollama_reload_readout.py")
_spec = importlib.util.spec_from_file_location("ollama_reload_readout", _PATH)
ro = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ro)


def _ps(models):
    r = MagicMock()
    r.json.return_value = {"models": models}
    return r


def _loaded(ctx=None, name=None):
    return {"name": name or analyst.ANALYST_MODEL, "model": name or analyst.ANALYST_MODEL,
            "context_length": analyst._NUM_CTX if ctx is None else ctx}


def _run(monkeypatch, ps=None, ps_error=None, post_reply=None, post_error=None, enabled=True):
    monkeypatch.setattr(config, "OLLAMA_KEEP_WARM_ENABLED", enabled, raising=False)
    monkeypatch.setattr(config, "OLLAMA_KEEP_WARM_KEEP_ALIVE_S", 600, raising=False)
    reply = MagicMock()
    reply.json.return_value = post_reply if post_reply is not None else {"done": True,
                                                                         "done_reason": "load"}
    with patch("requests.get", side_effect=ps_error, return_value=_ps(ps or [])) as get, \
         patch("requests.post", side_effect=post_error, return_value=reply) as post:
        out = tasks._ollama_keep_warm_body()
    return out, get, post


def test_a_loaded_model_gets_a_load_only_request_with_the_analysts_options(monkeypatch):
    out, get, post = _run(monkeypatch, ps=[_loaded()])
    assert out == "refreshed"
    get.assert_called_once_with(f"{analyst.OLLAMA_HOST}/api/ps", timeout=tasks._KEEP_WARM_PS_TIMEOUT_S)
    (url,), kw = post.call_args
    assert url == f"{analyst.OLLAMA_HOST}/api/generate"
    body = kw["json"]
    assert "prompt" not in body                                # load-only: no completion
    assert body["model"] == analyst.ANALYST_MODEL
    assert body["options"] == analyst._ollama_options()      # exactly the analyst's (num_ctx too)
    assert body["keep_alive"] == "600s" and body["stream"] is False
    assert kw["timeout"] == tasks._KEEP_WARM_POST_TIMEOUT_S


def test_the_ps_name_with_a_latest_tag_matches(monkeypatch):
    monkeypatch.setattr(analyst, "ANALYST_MODEL", "helios-analyst")      # no tag of its own
    out, _, post = _run(monkeypatch, ps=[_loaded(name="helios-analyst:latest")])
    assert out == "refreshed" and post.call_args.kwargs["json"]["model"] == "helios-analyst"


def test_not_loaded_is_left_to_the_next_analysis(monkeypatch):
    out, _, post = _run(monkeypatch, ps=[{"name": "qwen2.5:7b", "model": "qwen2.5:7b",
                                          "context_length": 8192}])
    assert out == "not loaded"
    post.assert_not_called()                                    # never loads a model


def test_another_context_is_never_forced_to_reload(monkeypatch):
    """The weekly self-review loads the 72B at num_ctx 8192: a ping with the
    analyst's 32768 would make ollama reload it, so none is sent."""
    out, _, post = _run(monkeypatch, ps=[_loaded(ctx=8192)])
    assert out == "loaded at another context (8192)"
    post.assert_not_called()


def test_off_reads_nothing(monkeypatch):
    out, get, post = _run(monkeypatch, ps=[_loaded()], enabled=False)
    assert out == "off"
    get.assert_not_called() and post.assert_not_called()


@pytest.mark.parametrize("kw, expected", [
    ({"ps_error": ConnectionError("down")}, "ps unreadable"),
    ({"ps": [_loaded()], "post_error": TimeoutError()}, "failed: TimeoutError"),
    ({"ps": [_loaded()], "post_reply": {"done": True, "done_reason": "stop"}},
     "unexpected reply (stop)"),
])
def test_failures_never_raise(monkeypatch, kw, expected):
    out, _, _ = _run(monkeypatch, **kw)
    assert out == expected


def test_the_task_returns_the_pass_and_the_beat_window():
    with patch.object(tasks, "_ollama_keep_warm_body", return_value="refreshed"):
        assert tasks.ollama_keep_warm.run() == "refreshed"
    entry = tasks.app.conf.beat_schedule["ollama-keep-warm"]
    assert entry["task"] == "tasks.ollama_keep_warm"
    sched = entry["schedule"]
    assert sched.minute == set(range(0, 60, 4)) and sched.hour == set(range(5, 19))
    assert sched.day_of_week == {1, 2, 3, 4, 5}
    assert entry["options"]["queue"] == "ops"


def test_shipped_defaults():
    assert config.OLLAMA_KEEP_WARM_ENABLED is True
    assert config.OLLAMA_KEEP_WARM_KEEP_ALIVE_S == 600
    # keep_alive outlasts one missed ping (4-minute beat)
    assert config.OLLAMA_KEEP_WARM_KEEP_ALIVE_S > 2 * 4 * 60


def test_no_analyst_source_is_touched():
    """The keep-warm reads the analyst's options; it doesn't define its own."""
    src = inspect.getsource(tasks._ollama_keep_warm_body)
    assert "analyst._ollama_options()" in src and "num_ctx\":" not in src


# ── the readout ──────────────────────────────────────────────────────────────

_LINES = [
    '2026-11-24T09:20:00-05:00 helios ollama[8836]: [GIN] 2026/11/24 - 09:20:00 | 200 |         3m10s |       127.0.0.1 | POST     "/api/generate"',
    '2026-11-24T09:30:49-05:00 helios ollama[8836]: time=x level=WARN source=server.go:114 msg="requested context size too large for model" num_ctx=262144 n_ctx_train=32768',
    '2026-11-24T09:30:49-05:00 helios ollama[8836]: time=x level=INFO source=llama_server.go:433 msg="starting llama-server" cmd="/usr/local/lib/ollama/llama-server --model /usr/share/ollama/.ollama/models/blobs/sha256-e80424694df1d7717329 -c 32768"',
    '2026-11-24T09:32:16-05:00 helios ollama[8836]: time=x level=INFO source=llama_server.go:1315 msg="llama-server started in 86.83 seconds"',
    '2026-11-24T09:32:16-05:00 helios ollama[8836]: time=x level=INFO source=llama_server.go:1315 msg="llama-server started in 86.88 seconds"',
    '2026-11-24T09:32:17-05:00 helios ollama[8836]: [GIN] 2026/11/24 - 09:32:17 | 200 |         1m30s |       127.0.0.1 | POST     "/api/generate"',
    '2026-11-24T09:33:00-05:00 helios ollama[8836]: [GIN] 2026/11/24 - 09:33:00 | 200 |      92.633µs |       127.0.0.1 | GET      "/api/ps"',
    '2026-11-24T09:35:00-05:00 helios ollama[8836]: time=x level=INFO source=llama_server.go:433 msg="starting llama-server" cmd="... sha256-e80424694df1d7717329 -c 8192"',
    '2026-11-24T09:35:40-05:00 helios ollama[8836]: time=x level=INFO source=llama_server.go:1315 msg="llama-server started in 40.00 seconds"',
]


def test_readout_counts_one_load_per_start_and_its_gap():
    loads = ro.parse(_LINES)
    assert [x["load_s"] for x in loads] == [86.83, 40.0]           # the first "started in" only
    assert [x["auto_ctx"] for x in loads] == [True, False]
    assert [x["gap_s"] for x in loads] == [649.0, 163.0]           # since the last generate ended
    s = ro.summarise(loads)
    assert s == {"loads": 2, "load_s": 126.8, "auto_ctx_loads": 1, "after_expiry": 1,
                 "before_expiry": 1, "median_gap_s": 406.0, "models": {"e80424694df1": 2}}


@pytest.mark.parametrize("raw, secs", [("1m30s", 90.0), ("4m40s", 280.0), ("92.633µs", 0.000092633),
                                       ("1.825537ms", 0.001825537), ("12.5s", 12.5),
                                       ("1h2m3s", 3723.0)])
def test_gin_latencies(raw, secs):
    assert ro._secs(raw, None) == pytest.approx(secs)


def test_readout_windows_a_day_and_reads_only():
    seen = []

    def fetch(since, until):
        seen.append((since, until))
        return _LINES
    text = ro.readout([date(2026, 11, 24)], "09:30-09:34", fetch=fetch)
    assert "| 2026-11-24 | 09:30-09:34 | 1 | 86.8 | 1 | 1 | 0 | 649.0 | e80424694df1 x1 |" in text
    assert seen[0][0] == datetime(2026, 11, 24, 8, 30, tzinfo=ro.NY)   # an hour early, for the gap
    src = inspect.getsource(ro.journal)
    assert '"journalctl", "-u", "ollama"' in src


def test_iso_offset_is_normalised():
    assert ro._iso("2026-11-24T09:30:49-0500 helios x").startswith("2026-11-24T09:30:49-05:00 ")
