"""The log-only shadows (roadmap 01(c)) must leave what the models read
byte-identical. These hashes are the analyst and screener prompts at
c93ebe5, before the shadows. A deliberate prompt change (Luke's call)
updates them in the same commit: the screener's gained the new_fact field."""
import hashlib
from unittest.mock import patch

from agents import analyst, screener

_CAND = {"ticker": "NVDA", "role": "Accelerator", "tier": "Core", "sector": "Semis", "held": True}


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def test_analyst_prompt_template_unchanged():
    assert _sha(analyst._prompt_template_full_text())[:12] == "9ff2d21497b2"
    assert analyst._template_shas()["prompt_template_sha"] == "20741dbf0d97"


def test_analyst_rendered_prompt_unchanged():
    with patch.object(analyst, "_build_track_record_text", return_value="TRACK RECORD"):
        p = analyst._build_prompt(_CAND, "Current Price: $100.00\nBRIEF", "THESIS",
                                  {"regime": "Neutral", "score": 50}, "PHILO")
    assert _sha(p) == "afaea214e8889a441571664394097763fdcb42fe2dffcba5dfa3c21a9a27397d"


def test_screener_prompt_template_unchanged():
    assert _sha(screener._SCREENER_PROMPT) == (
        "ee4bf82515e1552f6896ab06be54e81183c029d8487330b2368628c1f8d83ec1")
