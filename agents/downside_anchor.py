"""Record-only downside anchoring on a verdict (audit 2026-11-26-1253 #1).

It runs after the reply, from the decision dict in analyst._analyze_inner,
beside target_anchor, and goes on signals.decision.downside_anchor. Nothing in
the prompt, the brief, the gates, sizing or routing reads it. Pure: no I/O.
Never raises.

From the prompt text the model was sent (the values it saw):
  price             the brief's "Current Price: $X" (agents.plans._PRICE_RE,
                    the first match; price_lines counts them).
  lines             the brief's downside reference lines, each with its level,
                    pct_vs_price ((level / price - 1) x 100, 2 dp),
                    diff_pp (downside_pct - pct_vs_price, 2 dp) and equals:
    support_1, support_2   the "Support: $X (...); $Y (...)" rungs, nearest
                           first (context_engine._price_structure_section);
                           detail is the rung's label as printed.
    stop                   "protective stop $X" (held names only;
                           context_engine's POSITION CONTEXT line).
    low_52w                "from the 52-week low ($X on D)", or the
                           "N-session low" when the cache is shorter
                           (_price_history_section); span says which.
                    A line absent from the prompt is None.
  downside_pct      model_output.expected_downside_pct as the model wrote it
                    (a finite number; a bool or text is None). implied_level
                    is price x (1 + downside_pct / 100), the level that
                    percent names; downside_sign is "negative", "positive" or
                    "zero".
  equals            |implied_level / level - 1| < target_anchor.TARGET_EQUALS_TOL
                    (0.5%, the tolerance target_anchor uses), None when
                    either side is missing. equals_tol stores it.
  matched           the line names whose equals is True, in the order above
                    ([] when none, None when there is no downside_pct or no
                    price).
  downside_side     "support" (either rung), "stop", "low_52w", joined with
                    "+" in that order when more than one matches, "none" when
                    none does, None when matched is None.
  target_side       the same for the bull target, from
                    target_anchor.targets_record on the same inputs:
                    "street", "fv", "street+fv", "none", or None when
                    target_equals_street and target_equals_fv are both None.
  anchor_pair       target_side + "+" + downside_side as they are (e.g.
                    "street+support", "street+stop", "fv+support",
                    "none+support", "street+none"); None when either side is
                    None. A mechanical join, not a grouping: which pairs count
                    together (an "other" bucket, a looser band) is Luke's, and
                    the raw comparisons above let any grouping be reapplied.
"""
from __future__ import annotations

import math
import re

_PRICE = r"\$([\d,]+(?:\.\d+)?)"
_SUPPORT_LINE_RE = re.compile(r"^Support: (.*)$", re.M)
_RUNG_RE = re.compile(_PRICE + r" \(([^)\n]*)\)")
_STOP_RE = re.compile(r"protective stop " + _PRICE)
_LOW_RE = re.compile(r"from the (52-week|\d+-session) low \(" + _PRICE + r" on ([^)\n]*)\)")
LINE_NAMES = ("support_1", "support_2", "stop", "low_52w")
_SIDE_OF = {"support_1": "support", "support_2": "support", "stop": "stop", "low_52w": "low_52w"}
_SIDES = ("support", "stop", "low_52w")


def _finite(v):
    try:
        if isinstance(v, bool):
            return None
        v = float(str(v).replace(",", "")) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _level(v):
    v = _finite(v)
    return v if v is not None and v > 0 else None


def _pct_number(v):
    """The model's downside percent: a real number, not a bool or a string."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return _finite(v)


def brief_downside_lines(prompt: str | None) -> dict:
    """The brief's price and downside reference lines (pure; never raises)."""
    out = {"price": None, "price_lines": 0, "support_lines": 0,
           "lines": {k: None for k in LINE_NAMES}}
    try:
        text = prompt or ""
        from agents.plans import _PRICE_RE
        prices = list(_PRICE_RE.finditer(text))
        out["price_lines"] = len(prices)
        if prices:
            out["price"] = _level(prices[0].group(1))
        sup = list(_SUPPORT_LINE_RE.finditer(text))
        out["support_lines"] = len(sup)
        if sup:
            for name, m in zip(("support_1", "support_2"), _RUNG_RE.finditer(sup[0].group(1))):
                lv = _level(m.group(1))
                if lv is not None:
                    out["lines"][name] = {"level": lv, "detail": m.group(2).strip()}
        m = _STOP_RE.search(text)
        if m and _level(m.group(1)) is not None:
            out["lines"]["stop"] = {"level": _level(m.group(1))}
        m = _LOW_RE.search(text)
        if m and _level(m.group(2)) is not None:
            out["lines"]["low_52w"] = {"level": _level(m.group(2)), "span": m.group(1),
                                       "date": m.group(3).strip()}
    except Exception:
        pass
    return out


def _side(names, order) -> str:
    return "+".join(n for n in order if n in names) or "none"


def downside_anchor_record(model_output: dict | None, parsed: dict | None,
                           prompt: str | None) -> dict:
    """signals.decision.downside_anchor. Off (config.DOWNSIDE_ANCHOR_RECORD_ENABLED
    False): {"enabled": False}. model_output gives the downside percent;
    parsed and prompt give the target side exactly as target_anchor reads
    them. Never raises."""
    try:
        import config
        if not getattr(config, "DOWNSIDE_ANCHOR_RECORD_ENABLED", False):
            return {"enabled": False}
        from agents.target_anchor import TARGET_EQUALS_TOL, targets_record
        rec = brief_downside_lines(prompt)
        price = rec["price"]
        d = _pct_number((model_output or {}).get("expected_downside_pct")
                        if isinstance(model_output, dict) else None)
        implied = round(price * (1 + d / 100), 4) if price is not None and d is not None else None
        missing = {}
        if d is None:
            missing["downside_pct"] = "unparsed"
        if price is None:
            missing["price"] = "no Current Price line in the prompt"
        matched = None if implied is None else []
        for name in LINE_NAMES:
            ln = rec["lines"][name]
            if ln is None:
                continue
            lv = ln["level"]
            ln["pct_vs_price"] = round((lv / price - 1) * 100, 2) if price else None
            ln["diff_pp"] = (round(d - ln["pct_vs_price"], 2)
                             if d is not None and ln["pct_vs_price"] is not None else None)
            ln["equals"] = abs(implied / lv - 1) < TARGET_EQUALS_TOL if implied is not None else None
            if ln["equals"]:
                matched.append(name)
        downside_side = None if matched is None else _side({_SIDE_OF[n] for n in matched}, _SIDES)
        tgt = targets_record(parsed, prompt)
        st, fv = tgt.get("target_equals_street"), tgt.get("target_equals_fv")
        target_side = (None if st is None and fv is None
                       else _side({n for n, v in (("street", st), ("fv", fv)) if v}, ("street", "fv")))
        rec.update(downside_pct=d, implied_level=implied,
                   downside_sign=(None if d is None else
                                  "negative" if d < 0 else "positive" if d > 0 else "zero"),
                   equals_tol=TARGET_EQUALS_TOL, matched=matched,
                   downside_side=downside_side, target_side=target_side,
                   target_equals_street=st, target_equals_fv=fv,
                   anchor_pair=(f"{target_side}+{downside_side}"
                                if target_side is not None and downside_side is not None else None),
                   missing=missing)
        return rec
    except Exception as e:
        return {"error": type(e).__name__}
