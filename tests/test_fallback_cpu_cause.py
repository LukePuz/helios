"""The keyword-fallback alert and provenance name a starved CPU (agents/
screener._fallback_alert_cause, _cpu_load, _top_cpu_processes; audit
2026-12-07 07:23 #1a). No network; top and the load average are patched."""
from types import SimpleNamespace
from unittest.mock import patch

from agents import screener

TOP = """top - 05:55:01 up 28 days, 19:33,  1 user,  load average: 31.00, 33.31, 28.53
Tasks: 500 total

    PID USER      PR  NI    VIRT    RES    SHR S  %CPU  %MEM     TIME+ COMMAND
2925787 ollama    20   0   15.0g  13.1g   8692 R 960.0  21.5      7,51 llama-server
3042765 luke      20   0   14060   6312   4124 R  13.3   0.0   0:00.04 top
1039024 10125     10 -10   42.5g 547980  64020 S  40.0   0.9 105:24.35 com.supercell.clashroyale
2921345 luke      20   0   32.7g  97400  75960 S  33.3   0.2   9:14.64 chromium
1 root 20 0 1 1 1 S 1.0 0.0 0:01 systemd
"""


def test_top_processes_skip_top_itself():
    first = TOP.replace("960.0", "0.0").replace("40.0", "99.0")   # frame 1 is ignored
    with patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=first + TOP,
                                                              stderr="")):
        assert screener._top_cpu_processes() == ["llama-server 960%", "com.supercell.clashr 40%",
                                                 "chromium 33%"]


def test_top_unreadable_is_empty():
    with patch("subprocess.run", side_effect=FileNotFoundError("top")):
        assert screener._top_cpu_processes() == []


def test_saturated_cpu_is_named_with_the_busiest():
    with patch("os.getloadavg", return_value=(31.0, 33.3, 28.5)), patch("os.cpu_count", return_value=24), \
         patch("agents.screener._top_cpu_processes", return_value=["llama-server 960%", "chromium 33%"]):
        text = screener._fallback_alert_cause()
    assert text.startswith("the CPU is saturated (load 31 on 24 cores; busiest: llama-server 960%")
    assert "stop other CPU work" in text


def test_busy_cpu_below_the_core_count_is_named_busy():
    with patch("os.getloadavg", return_value=(14.0, 13.0, 12.0)), patch("os.cpu_count", return_value=24), \
         patch("agents.screener._top_cpu_processes", return_value=["qemu 300%"]):
        assert screener._fallback_alert_cause().startswith("the CPU is busy (load 14 on 24 cores; busiest: qemu")


def test_idle_cpu_points_at_the_server():
    with patch("os.getloadavg", return_value=(3.0, 3.0, 3.0)), patch("os.cpu_count", return_value=24), \
         patch("agents.screener._top_cpu_processes") as top:
        assert screener._fallback_alert_cause() == "check the 7B model server (load 3 on 24 cores)"
    top.assert_not_called()


def test_unreadable_load_still_reads_well():
    with patch("os.getloadavg", side_effect=OSError("no")):
        assert screener._fallback_alert_cause() == "check the 7B model server"
        assert screener._cpu_load() == (None, None)


def test_cause_record_carries_the_load():
    with patch("os.getloadavg", return_value=(31.04, 1, 1)), patch("os.cpu_count", return_value=24):
        rec = screener._fallback_cause_record("ollama_unavailable", {"cause": "read_timeout",
                                                                      "host": "h", "elapsed_s": 60.0})
    assert rec["fallback_load1"] == 31.0 and rec["fallback_ncpu"] == 24
    assert rec["fallback_cause"] == "read_timeout"
