"""Record-only filing-lag tag for screener items (audit 2026-11-26-1453 #3).

A headline built from an ownership filing reports a past trade. A 13F lists
holdings as of the quarter's end and is due up to 45 days after it; a Form 4
(insider) is due within two business days; a congressional trade report
within 45 days. On 11-26 "Two Sigma Raised Its Nvidia Stake 67%" (a Q3 13F)
reached the analyst with new_fact true. These patterns tag such titles, so
the screen's pass rate and new_fact can be counted for them. The tag is
computed after the 7B reply and goes on the screener provenance beside
new_fact. Nothing reads it: the screen, the prompt (and its sha) and routing
are unchanged. Any skip rule is Luke's.

Families (every pattern lives here; title only, no I/O):
  13f       institutional holdings: MarketBeat's "$TICK Stock: <Fund> Grows
            Holdings / Lowers Stake", "Stock Holdings Raised by",
            "Shares Acquired by", "<Fund> Sells N Shares of", "Buys New
            Position in"; 13F articles: "13F", "Q3 moves", "Raised Its
            Nvidia Stake", "Opened a $X Stake", "Exits Micron Stake",
            "Bought ... Last Quarter", "discloses ... stake".
  insider   a 13f or trade pattern with an officer word (CEO, director,
            insider ...), or "10b5-1", "trading plan", "direct holdings".
  congress  a 13f or trade pattern with "Rep." / "Sen." / Congressman.
kind is "insider" or "congress" when that marker is present, else "13f".

Limits: a company's own stake sale ("Nvidia Cuts Stake") matches like a
fund's (those headlines mostly come from the company's own 13F); a fund
that reports daily (ARK) matches too. "Takes a stake" is not a pattern
(a government or company investment is news). The match and pattern names
are stored, so any relabel can be reapplied.
"""
from __future__ import annotations

import hashlib
import json
import re

FILING_LAG_VERSION = 1

_CAP = r"(?-i:[A-Z][\w.&'’-]*)"                 # one capitalised word ("Nvidia", "IREN")
_POSS = r"(?:its|his|her|their|entire|[\w.&-]+['’]s)"
_MONEY = r"(?:\$[\d.,]+\s*(?:[KMB]|thousand|million|billion)?\s+)"
_MB_VERB = (r"(?:grows|raises|boosts|increases|lowers|trims|cuts|reduces|decreases|ups|"
            r"slash(?:es|ed|ing)|trimmed|boosted)")
_DONE_VERB = (r"(?:raised|cut|cuts|trimmed|trims|slashed|slashes|sold|sells|dumped|dumps|exited|exits|"
              r"boosted|grew|doubled|tripled|quadrupled|lifted|upped|increased|reduced|lowered|added)")
_OPEN_VERB = r"(?:opened|opens|initiated|initiates|built|builds|building)"

_PATTERNS = (
    ("13f_form", r"\b13-?F\b"),
    ("quarter_moves", r"\bQ[1-4]\s+(?:moves|holdings)\b"),
    ("every_move", r"\bevery move (?:he|she|they|it) made in the (?:first|second|third|fourth) quarter\b"),
    ("holdings_by", r"\bstock\s+(?:holdings|position)\s+(?:raised|lowered|boosted|increased|decreased|"
                    r"reduced|trimmed|cut|lessened|acquired|sold|bought|purchased)\s+by\b|"
                    r"\bstock\s+(?:acquired|sold|bought|purchased)\s+by\b"),
    ("shares_by", r"\bshares\s+(?:acquired|bought|sold|purchased)\s+by\b"),
    ("fund_verb_stake", rf"\b{_MB_VERB}\s+(?:its\s+|(?:{_CAP}|\([A-Z.]+\))\s+){{0,4}}(?:stake|holdings)\b(?!s)"),
    ("fund_verb_stakes_in", rf"\b{_MB_VERB}\s+stakes\s+in\b"),
    ("n_shares_of", r"\b(?:buys|sells|acquires|purchases|bought|sold|acquired|purchased)\s+"
                    r"(?:[\d,.]+\s*(?:million\s+)?)shares\s+of\b"),
    ("shares_added_to", r"\bshares\s+added\s+to\b[^.?!]{0,80}\bportfolio\b"),
    ("new_position", rf"\b(?:buys|acquires|takes|makes|purchases|initiates|opens|establishes)\s+(?:a\s+)?"
                     rf"new\s+{_MONEY}?(?:position|stake|holding|investment)\s+in\b"),
    ("takes_position_in", r"\btakes\s+position\s+in\b"),
    ("possessive_stake", rf"\b{_DONE_VERB}\b[^.?!]{{0,30}}?\b{_POSS}\s+(?:\S+\s+){{0,3}}?(?:stakes?|holdings)\b"),
    ("opened_stake", rf"\b{_OPEN_VERB}\b[^.?!]{{0,60}}?\bstakes?\b"),
    ("exits_stake", r"\bexit(?:s|ed)?\b[^.?!]{0,30}?\bstakes?\b"),
    ("last_quarter", r"\b(?:bought|sold|dumped|exited|added|cut|trimmed|loaded up on|piled into)\b(?!\s+back)"
                     r"[^.?!]{0,50}?\blast quarter\b"),
    ("disclosed_stake", r"\b(?:disclos|reveal|report)\w*\b[^.?!]{0,40}?\bstakes?\b|"
                        r"\bstakes?\s+(?:reveal|disclosure)\b|\bstakes?\b[^.?!]{0,60}?\breported by\b"),
    ("stake_filing", r"\bstakes?\b[^.?!]{0,40}?\bfiling\b"),
    ("top_holding", r"\b(?:top|largest|biggest|new)\s+(?:no\.\s*1\s+|\d+\s+)?holdings?\b"),
    ("filing_shows", r"\bfilings?\b[^.?!]{0,30}?\b(?:shows?|reveals?)\b[^.?!]{0,30}?\b(?:stakes?|holdings)\b"),
    ("trading_plan", r"\b10b5-1\b|\btrading plan\b"),
    ("direct_holdings", r"\bdirect(?:ly)?\s+(?:holdings|held)\b"),
)
_COMPILED = tuple((name, re.compile(p, re.I)) for name, p in _PATTERNS)
_INSIDER = re.compile(r"\b(?:insiders?|CEO|CFO|COO|CTO|chair(?:man|woman)?|directors?|president|EVP|SVP|"
                      r"officer|founder)\b|\b401\(k\)|\b10b5-1\b|\btrading plan\b|\bdirect(?:ly)?\s+(?:holdings|held)\b",
                      re.I)
# A pattern counts only when its title also matches the first regex here and
# not the second (None: no condition).
_CONDITIONS = {
    "last_quarter": (re.compile(r"\b(?:funds?|billionaires?|investors?|hedge|shares?)\b", re.I), None),
    "top_holding": (None, re.compile(r"\bmy\s+(?:single\s+)?(?:top|largest|biggest|new)\b|"
                                     r"\bholding\s+compan", re.I)),
}
_CONGRESS = re.compile(r"\b(?:Rep\.|Sen\.|Representative|Senator|Congress(?:man|woman))\s", re.I)


def patterns_sha() -> str:
    """12 hex of the patterns and markers, so a change shows in the record."""
    cond = {k: [None if r is None else r.pattern for r in v] for k, v in sorted(_CONDITIONS.items())}
    blob = json.dumps([_PATTERNS, cond, _INSIDER.pattern, _CONGRESS.pattern])
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


_SHA = patterns_sha()


def _condition_holds(name: str, text: str) -> bool:
    need, veto = _CONDITIONS.get(name, (None, None))
    return (need is None or bool(need.search(text))) and (veto is None or not veto.search(text))


def classify(title) -> dict:
    """{tagged, kind, patterns, match} for a title (pure; never raises).
    Untagged: tagged False, the rest None or []."""
    out = {"tagged": False, "kind": None, "patterns": [], "match": None}
    try:
        text = title if isinstance(title, str) else ""
        hits = [(name, m) for name, rx in _COMPILED for m in (rx.search(text),)
                if m and _condition_holds(name, text)]
        if not hits:
            return out
        out.update(tagged=True, patterns=[n for n, _ in hits], match=hits[0][1].group(0)[:80],
                   kind=("congress" if _CONGRESS.search(text) else
                         "insider" if _INSIDER.search(text) else "13f"))
    except Exception:
        out = {"tagged": None, "kind": None, "patterns": [], "match": None, "error": True}
    return out


def filing_lag_record(title, new_fact) -> dict:
    """provenance.filing_lag_tag: classify(title) with the screen's new_fact
    beside it, the patterns' sha and the version. On every screen with
    provenance (tagged False when no pattern matches). Never raises."""
    rec = classify(title)
    rec.update(new_fact=new_fact if isinstance(new_fact, bool) else None,
               patterns_sha=_SHA, version=FILING_LAG_VERSION)
    return rec
