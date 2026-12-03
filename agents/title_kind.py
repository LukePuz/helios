"""Record-only title kinds for screener items (roadmap 04eh; audit 2026-11-24
14:56 #3). The screener prompt says an analyst cut or downgrade counts the
same as a raise or upgrade, and that "Why is X stock falling/rising today?"
pieces are not relevant. On 11-24 MRVL's Susquehanna target cut and a "Sell
(Rating Downgrade)" were screened out while "Why Marvell Stock Is Moving
With Nvidia Fueled AI Chip Optimism" passed. These patterns tag the title so
the screener's pass rate can be counted per kind and direction. Nothing
reads the tag: the screen, the prompt and routing are unchanged (a keyword
backstop would be Luke's).

Kinds (all patterns live here; the first two are the screener's own
_RATING_DOWN and _PT_LOWERED):
  rating_action   an analyst rating or price-target change. direction:
                  "down" (a downgrade, "<Firm> down TICK:", a target cut or
                  lowered, "-> Sell/Underweight/Underperform"), "up" (an
                  upgrade, "<Firm> up TICK:", a target raised, "-> Buy/
                  Overweight/Outperform"), "mixed" when both match
                  (roundups of upgrades and downgrades). A maintained or
                  reiterated target matches neither.
  why_moving      "Why is X stock falling/up/moving ...", "Why X shares are
                  surging", "Why did X stock move?", "What's going on with
                  X ...". direction: "up" or "down" from the verb, None for
                  move/moving.
A title can match both; title_kind is rating_action then, and kinds lists
every match. Case-insensitive except the ticker forms, which need capitals.
No I/O."""
import hashlib
import json
import re

TITLE_KIND_VERSION = 1

_UP_VERBS = (r"up|higher|ris(?:ing|es?)|rose|surg(?:ing|es?|ed)|soar(?:ing|s|ed)?|"
             r"jump(?:ing|s|ed)?|climb(?:ing|s|ed)?|gain(?:ing|s|ed)?|rall(?:ying|ies|ied|y)|"
             r"pop(?:ping|s|ped)?|spik(?:ing|es?|ed)|skyrocket(?:ing|s|ed)?|rebound(?:ing|s|ed)?")
_DOWN_VERBS = (r"down|lower|fall(?:ing|s)?|fell|slid(?:ing|es?)?|sink(?:ing|s)?|sank|"
               r"plung(?:ing|es?|ed)|tumbl(?:ing|es?|ed)|drop(?:ping|s|ped)?|crash(?:ing|es|ed)?|"
               r"los(?:ing|es?)|lost|nosediv(?:ing|es?|ed)|slump(?:ing|s|ed)?|tank(?:ing|s|ed)?|"
               r"declin(?:ing|es?|ed)|dip(?:ping|s|ped)?")
_MOVE_VERBS = r"mov(?:ing|es?|ed)"
_VERB = re.compile(rf"\b(?:(?P<up>{_UP_VERBS})|(?P<down>{_DOWN_VERBS})|(?P<move>{_MOVE_VERBS}))\b",
                   re.I)

# Words before "upgrade(s)" that make it a product, not a rating.
_PRODUCT_UPGRADE = re.compile(
    r"\b(?:gpu|chip|product|software|hardware|firmware|network|system|platform|fleet|"
    r"data[-\s]center|infrastructure|annual|server|memory)\s+upgrad", re.I)

_RATING_UP = re.compile(r"\bup\s+[A-Z][A-Z0-9.\-]*:")               # "<Firm> up AMD: ..."
_PT_RAISED = re.compile(r"price target (?:raises|raised|hikes?|hiked|lifts?|lifted|boosts?)\b", re.I)


_CACHE: dict = {}


def _rating_patterns():
    """The rating-action patterns, built once (the first two are the
    screener's own, imported on first use to avoid a circular import)."""
    if "rating" in _CACHE:
        return _CACHE["rating"]
    from agents.screener import _PT_LOWERED, _RATING_DOWN
    _CACHE["rating"] = [
        ("down", _RATING_DOWN),
        ("down", _PT_LOWERED),
        ("down", re.compile(r"\bdowngrad(?:e[sd]?|ing)\b", re.I)),
        ("down", re.compile(
            r"\b(?:cut|cuts|lowers?|lowered|slash(?:es|ed)?|trims?|trimmed|reduces?|reduced)\b"
            r"[^.?!]{0,40}?\b(?:price\s+)?targets?\b", re.I)),
        ("down", re.compile(
            r"\b(?:price\s+)?targets?\s+(?:cut|lowered|slashed|trimmed|reduced)\b", re.I)),
        ("down", re.compile(r"(?:→|->)\s*(?:strong\s+)?(?:sell|underweight|underperform|reduce)\b", re.I)),
        ("up", _RATING_UP),
        ("up", _PT_RAISED),
        ("up", re.compile(r"\bupgrad(?:e[sd]?|ing)\b", re.I)),
        ("up", re.compile(
            r"\b(?:raises?|raised|lifts?|lifted|boosts?|boosted|hikes?|hiked)\b"
            r"[^.?!]{0,40}?\b(?:price\s+)?targets?\b", re.I)),
        ("up", re.compile(r"\b(?:price\s+)?targets?\s+(?:raised|lifted|hiked|boosted)\b", re.I)),
        ("up", re.compile(r"(?:→|->)\s*(?:strong\s+)?(?:buy|overweight|outperform)\b", re.I)),
    ]
    return _CACHE["rating"]


_WHY_PATTERNS = [
    # "Why Is Marvell Technology Stock Falling 5% Today?", "Why Marvell stock is
    # nosediving", "Why Did Alphabet Stock Move?", "Why AMD Shares Are Surging"
    ("why_stock", re.compile(
        r"\bwhy\s+(?:is|are|did|has|have|was|were)?\s*(?:[^\s?:]+\s+){0,6}?(?:stocks?|shares?)\s+"
        r"(?:(?:is|are|was|were|has|have|had|been|just|finally|so|still|today)\s+){0,2}"
        rf"(?:{_UP_VERBS}|{_DOWN_VERBS}|{_MOVE_VERBS})\b", re.I)),
    # "Why COIN, CRCL, NXXT Are Moving Today" (tickers, no "stock")
    ("why_tickers", re.compile(
        r"\b[Ww]hy\s+(?:[A-Z]{1,5}(?:,\s*|\s+and\s+|\s*&\s*))*[A-Z]{1,5}\s+(?:[Ii]s|[Aa]re)\s+"
        rf"(?i:{_UP_VERBS}|{_DOWN_VERBS}|{_MOVE_VERBS})\b")),
    # "What's Going On With Bloom Energy Stock Tuesday?", "IBM Stock Moves
    # Lower: What's Going On?"
    ("whats_going_on", re.compile(r"\bwhat(?:['’]s|\s+is)\s+going\s+on(?:\s+with\b|\s*\?)", re.I)),
]


def patterns_sha() -> str:
    """12 hex over every pattern (name, direction, text, flags), so records
    made with different lists can be told apart. Computed once."""
    if "sha" in _CACHE:
        return _CACHE["sha"]
    spec = [["rating", d, p.pattern, int(p.flags)] for d, p in _rating_patterns()]
    spec += [["why", n, p.pattern, int(p.flags)] for n, p in _WHY_PATTERNS]
    spec += [["verb", "", _VERB.pattern, int(_VERB.flags)],
             ["product_upgrade", "", _PRODUCT_UPGRADE.pattern, int(_PRODUCT_UPGRADE.flags)]]
    _CACHE["sha"] = hashlib.sha256(json.dumps(spec).encode()).hexdigest()[:12]
    return _CACHE["sha"]


def _rating_direction(title: str) -> str | None:
    dirs = set()
    for d, pat in _rating_patterns():
        for m in pat.finditer(title):
            if d == "up" and m.group(0).lower().startswith("upgrad") and \
                    _PRODUCT_UPGRADE.search(title[max(0, m.start() - 30):m.end()]):
                continue
            dirs.add(d)
    if not dirs:
        return None
    return "mixed" if len(dirs) > 1 else dirs.pop()


def _why_match(title: str) -> tuple[str | None, str | None]:
    """(pattern name, direction) of the first why_moving pattern the title
    matches, else (None, None)."""
    for name, pat in _WHY_PATTERNS:
        m = pat.search(title)
        if not m:
            continue
        if name == "whats_going_on":
            # The first up or down word anywhere in the title ("IBM Stock
            # Moves Lower: What's Going On?" is down); None without one.
            v = next((v for v in _VERB.finditer(title) if v.group("up") or v.group("down")), None)
        else:
            vs = list(_VERB.finditer(m.group(0)))
            v = vs[-1] if vs else None                 # the match ends on its verb
        direction = None
        if v is not None:
            direction = "up" if v.group("up") else "down" if v.group("down") else None
        return name, direction
    return None, None


def classify(title) -> dict | None:
    """{"title_kind", "direction", "kinds", "why_pattern"} for a title that
    matches a kind, else None. Raises nothing for a str or None."""
    t = str(title or "")
    if not t:
        return None
    rating = _rating_direction(t)
    why, why_dir = _why_match(t)
    kinds = [k for k, hit in (("rating_action", rating is not None), ("why_moving", why is not None))
             if hit]
    if not kinds:
        return None
    return {"title_kind": kinds[0],
            "direction": rating if rating is not None else why_dir,
            "kinds": kinds,
            "why_pattern": why}
