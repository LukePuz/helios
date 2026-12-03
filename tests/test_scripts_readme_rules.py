"""Guards for the readout rules in scripts/README.md, read as source text.

Nothing is imported or run. Scripts that broke a rule when these guards
were added are listed by name. A new script that breaks a rule fails here,
and so does an exempt script that stops breaking it (shrink the list).
"""
import pathlib
import re

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"
AGENTS_IMPORT = re.compile(r"^\s*(from|import)\s+agents\b", re.M)
USES_DB = re.compile(r"\bimport db\b|_get_conn|psycopg")

# Import agents.* (README: import only db). Existing, not yet reworked.
AGENTS_IMPORT_EXEMPT = {
    "batch_verify.py", "fire_test.py", "g33_resume_check.py", "prompt_ab.py",
    "prompt_order_ab.py", "redact_stored_prompts.py", "rr_vs_stop.py",
    "screener_tone_readout.py", "shadow_outcomes.py", "verdict_spread.py",
    # batch-1129 (branch predates this guard): imports agents.story_dedup only,
    # whose module imports are stdlib (agents/__init__.py is empty).
    "story_cluster_readout.py",
    # Stack 1130-1136 (built before this guard, live from 2026-12-03):
    # stale_catalyst_readout and screen_new_fact_readout import pure-stdlib
    # agents modules; stale_earnings_readout imports agents.screener inside a
    # function (that module calls load_dotenv), so it runs, like every db
    # readout, from the live clone with env -C.
    "screen_new_fact_readout.py", "stale_catalyst_readout.py", "stale_earnings_readout.py",
}
# DB readouts with no pooler-port (6543) check. Existing, not yet reworked.
PORT_CHECK_EXEMPT: set[str] = set()   # shadow_readout.py fixed 2026-11-30


def _src(name: str) -> str:
    return (SCRIPTS / name).read_text(encoding="utf-8")


def test_no_new_script_imports_agents():
    found = {p.name for p in SCRIPTS.glob("*.py") if AGENTS_IMPORT.search(_src(p.name))}
    assert found - AGENTS_IMPORT_EXEMPT == set(), "import only db (scripts/README.md)"


def test_agents_import_exemptions_are_current():
    for name in sorted(AGENTS_IMPORT_EXEMPT):
        assert AGENTS_IMPORT.search(_src(name)), f"{name} no longer imports agents: drop it"


def test_db_readouts_check_the_pooler_port():
    missing = {p.name for p in SCRIPTS.glob("*_readout.py")
               if USES_DB.search(_src(p.name)) and "6543" not in _src(p.name)}
    assert missing - PORT_CHECK_EXEMPT == set(), "readouts refuse unless port 6543"


def test_port_exemptions_are_current():
    for name in sorted(PORT_CHECK_EXEMPT):
        src = _src(name)
        assert USES_DB.search(src) and "6543" not in src, f"{name} is compliant now: drop it"


def test_readme_names_the_rules():
    text = _src("README.md")
    for rule in ("6543", "READ ONLY", "agents.*", "04:50"):
        assert rule in text
