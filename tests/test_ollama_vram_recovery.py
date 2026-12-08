"""Analyst model GPU-split recovery (tasks._ollama_vram_check, _gpu_other_apps,
keep-warm and the periodic probe; audit 2026-12-07 05:23 #1). No GPU, no
network, no DB: nvidia-smi, requests, db state and alerts are patched."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import tasks

SMI = ("2827765, /home/u/clashroyale_ai/.venv/bin/python, 15878\n"
       "2837424, .venv/bin/python, 900\n"
       "2923104, /usr/local/lib/ollama/llama-server, 4638\n"
       "2827765, /home/u/clashroyale_ai/.venv/bin/python, 15898\n")


def _smi(out=SMI, rc=0):
    return patch("subprocess.run", return_value=SimpleNamespace(returncode=rc, stdout=out, stderr=""))


def test_other_apps_sum_per_pid_skip_ollama_and_small():
    with _smi():
        apps = tasks._gpu_other_apps()
    assert apps == [{"pid": 2827765, "name": "python", "mib": 31776}]


def test_other_apps_none_when_unreadable():
    with _smi(rc=9):
        assert tasks._gpu_other_apps() is None
    with patch("subprocess.run", side_effect=FileNotFoundError("nvidia-smi")):
        assert tasks._gpu_other_apps() is None


def test_parser_handles_commas_unknown_memory_and_ollama_dirs():
    out = ("11, /opt/a,b/train.py, 4000\n"
           "12, /home/u/ollama-tools/bin/python, 3000\n"
           "13, /usr/bin/python3, [N/A]\n"
           "14, /usr/bin/ollama, 9000\n"
           "15, /usr/local/lib/ollama/ollama_llama_server, 9000\n")
    with _smi(out):
        apps = tasks._gpu_other_apps()
    assert [a["pid"] for a in apps] == [13, 11, 12]
    assert apps[0]["mib"] is None and apps[1]["name"] == "train.py"


def test_unknown_memory_counts_as_foreign_in_the_alert():
    out, _, post, send = _check(0.3, [{"pid": 13, "name": "python3", "mib": None}])
    assert out == "foreign" and not post.called and "memory unknown" in send.call_args[0][0]


def test_only_ollama_means_no_other_apps():
    with _smi("2923104, /usr/local/lib/ollama/llama-server, 23000\n"):
        assert tasks._gpu_other_apps() == []


class _State(dict):
    def get_state(self, k):
        return self.get(k)

    def set_state(self, k, v):
        self[k] = v


def _check(share, others, state=None, on=True, unlisted=0):
    st = _State(state or {})
    post = MagicMock()
    with patch("config.OLLAMA_VRAM_RECOVERY_ENABLED", on), \
         patch("tasks._gpu_other_apps", return_value=others), \
         patch("tasks._gpu_unlisted_mib", return_value=unlisted), \
         patch("db.get_state", st.get_state), patch("db.set_state", st.set_state), \
         patch("requests.post", post), patch("alerts._send") as send:
        out = tasks._ollama_vram_check(share, "test")
    return out, st, post, send


@pytest.mark.parametrize("share", [None, 0.90, 0.96, 1.0])
def test_at_or_above_the_floor_does_nothing(share):
    out, st, post, send = _check(share, [])
    assert out is None and not post.called and not send.called and not st


def test_switch_off_does_nothing():
    out, st, post, send = _check(0.24, [], on=False)
    assert out is None and not post.called and not send.called


def test_foreign_process_alerts_once_and_never_unloads():
    others = [{"pid": 5, "name": "python", "mib": 32000}]
    out, st, post, send = _check(0.24, others)
    assert out == "foreign" and not post.called
    assert send.call_args.kwargs.get("_max_attempts") == 1
    msg = send.call_args[0][0]
    assert "24%" in msg and "python (pid 5, 31.2 GB)" in msg
    out2, _, _, send2 = _check(0.24, others, state=dict(st))
    assert out2 == "foreign" and not send2.called       # throttled


def test_no_other_process_unloads_with_its_own_key():
    out, st, post, send = _check(0.24, [])
    assert out == "unloaded" and "ollama_vram_unload_at" in st
    assert "ollama_restart_at" not in st          # never blocks the service restart
    body = post.call_args.kwargs["json"]
    assert body["keep_alive"] == 0 and "prompt" not in body
    out2, _, post2, _ = _check(0.24, [], state=dict(st))
    assert out2 == "throttled" and not post2.called


def test_a_recent_ollama_restart_blocks_the_unload():
    recent = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    out, _, post, _ = _check(0.24, [], state={"ollama_restart_at": recent})
    assert out == "throttled" and not post.called


def test_still_low_after_an_unload_escalates_to_the_restart():
    unloaded = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    with patch("tasks.restart_ollama_and_alert") as restart:
        out, _, post, _ = _check(0.24, [], state={"ollama_vram_unload_at": unloaded})
    assert out == "restart" and not post.called
    assert "after an unload" in restart.call_args[0][0]


def test_a_throttled_restart_reads_throttled():
    unloaded = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    with patch("tasks.restart_ollama_and_alert", return_value=False):
        out, _, post, _ = _check(0.24, [], state={"ollama_vram_unload_at": unloaded})
    assert out == "throttled" and not post.called


@pytest.mark.parametrize("age_min,expected", [(14, "throttled"), (16, "restart"), (29, "restart"),
                                              (31, "unloaded")])
def test_escalation_boundaries(age_min, expected):
    unloaded = (datetime.now(timezone.utc) - timedelta(minutes=age_min)).isoformat()
    with patch("tasks.restart_ollama_and_alert", return_value=True):
        out, _, _, _ = _check(0.24, [], state={"ollama_vram_unload_at": unloaded})
    assert out == expected


def test_an_old_unload_allows_a_fresh_unload():
    old = (datetime.now(timezone.utc) - timedelta(minutes=45)).isoformat()
    out, _, post, _ = _check(0.24, [], state={"ollama_vram_unload_at": old})
    assert out == "unloaded" and post.called


def test_unknown_gpu_state_alerts_and_never_unloads():
    out, st, post, send = _check(0.24, None)
    assert out == "gpu unknown" and not post.called and "unreadable" in send.call_args[0][0]


def test_unload_failure_is_reported_not_raised_and_consumes_no_key():
    st = _State()
    with patch("config.OLLAMA_VRAM_RECOVERY_ENABLED", True), \
         patch("tasks._gpu_other_apps", return_value=[]), \
         patch("tasks._gpu_unlisted_mib", return_value=0), \
         patch("db.get_state", st.get_state), patch("db.set_state", st.set_state), \
         patch("requests.post", side_effect=RuntimeError("down")):
        assert tasks._ollama_vram_check(0.5, "test") == "unload failed"
    assert not st


def test_db_error_on_the_throttle_does_not_act():
    with patch("config.OLLAMA_VRAM_RECOVERY_ENABLED", True), \
         patch("tasks._gpu_other_apps", return_value=[]), \
         patch("tasks._gpu_unlisted_mib", return_value=0), \
         patch("db.get_state", side_effect=RuntimeError("db")), \
         patch("requests.post") as post:
        assert tasks._ollama_vram_check(0.5, "test") == "throttled"
    assert not post.called


def _keep_warm(ps_model, check_out=None):
    from agents import analyst
    resp = MagicMock()
    resp.json.return_value = {"models": [ps_model]}
    post = MagicMock()
    post.return_value.json.return_value = {"done_reason": "load"}
    with patch("config.OLLAMA_KEEP_WARM_ENABLED", True), \
         patch("requests.get", return_value=resp), patch("requests.post", post), \
         patch("tasks._ollama_vram_check", return_value=check_out) as chk:
        out = tasks._ollama_keep_warm_body()
    return out, post, chk


def _model(share):
    from agents import analyst
    return {"name": analyst.ANALYST_MODEL, "size": 1000, "size_vram": int(1000 * share),
            "context_length": analyst._ollama_options().get("num_ctx")}


@pytest.mark.parametrize("acted", ["unloaded", "restart"])
def test_keep_warm_does_not_refresh_after_an_unload_or_restart(acted):
    out, post, chk = _keep_warm(_model(0.24), check_out=acted)
    assert out == f"degraded (24%, {acted})" and not post.called
    assert chk.call_args[0][0] == pytest.approx(0.24)


@pytest.mark.parametrize("acted", ["foreign", "throttled", "gpu unknown", "unload failed"])
def test_keep_warm_keeps_a_degraded_load_loaded_otherwise(acted):
    out, post, _ = _keep_warm(_model(0.24), check_out=acted)
    assert out == "refreshed" and post.called


def test_keep_warm_refreshes_a_full_load():
    out, post, chk = _keep_warm(_model(0.96), check_out=None)
    assert out == "refreshed" and post.called


def test_probe_reads_the_split_after_a_healthy_reply():
    resp = MagicMock()
    resp.json.return_value = {"response": "OK"}
    with patch("requests.post", return_value=resp), \
         patch("agents.analyst._ollama_ps_state", return_value={"vram_share": 0.3}), \
         patch("tasks._ollama_vram_check") as chk, \
         patch("tasks.restart_ollama_and_alert") as restart:
        tasks.check_ollama_gpu_health.run()
    chk.assert_called_once_with(0.3, "periodic check")
    restart.assert_not_called()


def test_readiness_vram_reads_share_and_apps():
    with patch("agents.analyst._ollama_ps_state", return_value={"vram_share": 0.5}), \
         patch("tasks._gpu_other_apps", return_value=[]):
        assert tasks._readiness_vram() == {"analyst_vram_share": 0.5, "gpu_other_apps": [],
                                           "below_floor": True}
    with patch("agents.analyst._ollama_ps_state", return_value=None), \
         patch("tasks._gpu_other_apps", return_value=None):
        assert tasks._readiness_vram()["below_floor"] is False


def test_shipped_defaults():
    src = open(tasks.__file__.replace("tasks.py", "config.py"), encoding="utf-8").read()
    assert "\nOLLAMA_VRAM_RECOVERY_ENABLED = True\n" in src
    assert "\nOLLAMA_VRAM_SHARE_FLOOR = 0.90\n" in src



def test_unlisted_graphics_memory_alerts_and_never_unloads_or_restarts():
    with patch("tasks.restart_ollama_and_alert") as restart:
        out, st, post, send = _check(0.3, [], unlisted=6000)
    assert out == "foreign" and not post.called and not restart.called
    assert "unlisted (graphics) GPU memory" in send.call_args[0][0]


def test_desktop_overhead_is_not_foreign():
    out, _, post, _ = _check(0.3, [], unlisted=60)
    assert out == "unloaded" and post.called


def _smi_seq(gpu, apps, rc=0):
    outs = iter([SimpleNamespace(returncode=rc, stdout=gpu, stderr=""),
                 SimpleNamespace(returncode=rc, stdout=apps, stderr="")])
    return patch("subprocess.run", side_effect=lambda *a, **k: next(outs))


def test_unlisted_is_used_minus_all_compute_apps():
    with _smi_seq("23155\n22755\n", "2925442, 23124\n2925442, 22732\n"):
        assert tasks._gpu_unlisted_mib() == 54
    with _smi_seq("23155\n22755\n", "2925442, 15000\n2925442, 15000\n"):
        assert tasks._gpu_unlisted_mib() == 15910


def test_unlisted_none_when_unreadable():
    with _smi_seq("", "", rc=9):
        assert tasks._gpu_unlisted_mib() is None
