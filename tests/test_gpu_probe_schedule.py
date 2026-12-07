"""check-ollama-gpu runs off the half-hour (limitations audit 2026-12-07
03:23 #3), so it no longer takes an ops fork in the :00:5x / :30:5x burst."""
from celery.schedules import crontab

import tasks


def test_gpu_probe_is_at_12_and_42_every_hour():
    entry = tasks.app.conf.beat_schedule["check-ollama-gpu"]
    sched = entry["schedule"]
    assert isinstance(sched, crontab)
    assert sched.minute == {12, 42}
    assert sched.hour == set(range(24)) and sched.day_of_week == set(range(7))
    assert entry["task"] == "tasks.check_ollama_gpu_health"
    assert entry["options"]["expires"] == 1800
