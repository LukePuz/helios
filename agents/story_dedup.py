"""Story de-duplication and staleness shadow (record only).

The limitations audit of 2026-11-21 15:33 (finding 8) found the same story
analysed more than once on one ticker (one SEC-probe article on NVDA, re-titled
by its publisher, reached the 72B twice) and items 21-36 h old triggering
verdicts. The ingestion de-dup (seen_items: per-source id plus a normalised
title hash) misses a re-titled article and anything past the weekly prune.

For each event analysis, crew.deep_analyze calls story_dedup_record just
before the 72B call (the point where a live skip would save the GPU time) and
stores the result on the verdict's provenance.trigger.story_dedup:

- story_key: "<domain>|<normalised title>". The title is lower-cased and
  every run of non-word characters collapsed to one space. Only on a
  news.google.com link, whose titles always end in " - Publisher", is that
  suffix removed and used as the domain ("gn:<publisher>"); elsewhere a
  trailing " - ..." is part of the headline ("X Q3 - revenue beats" and
  "X Q3 - revenue misses" stay different stories). Otherwise the domain is
  the URL host without "www.", or the event source with no URL.
- duplicate_of: the newest earlier event verdict on the same ticker within
  STORY_DEDUP_WINDOW_HOURS whose URL (host and path; scheme, "www.", query
  and fragment dropped) or story_key is the same:
  {signal_id, timestamp, hours_before, match: "url" | "story_key",
  title_changed}. title_changed is true when the earlier verdict's
  normalised title differs (a re-titled or live-updated article at one URL,
  which can carry new facts).
- published_age_hours: decision time minus the item's own time
  (trigger.event_time, the first structured time key the source carries).
  A date-only time (a congressional trade date, an older Form 4
  filing_date) has no hour, so published_age_hours is None with
  published_age_reason "date_only", and published_age_hours_min is the
  lower bound measured from 23:59:59 ET that day. would_skip_stale is then
  True only when even that lower bound is past the cut-off, else None.
- would_skip_duplicate / would_skip_stale: labels at the cut-offs in
  config.py. None means "could not say" (read failed, no title, no time).
- event_cluster (a record that carries it is version 2; one without it, from
  the backfill or the error fallback, is version 1): the same event under a different
  title or publisher, which duplicate_of can't see. The title's words
  (title_tokens: function words, one-letter words and the ticker dropped)
  against each earlier event verdict's in the window, by Jaccard:
  best_score and its verdict, n_at_or_above STORY_EVENT_CLUSTER_JACCARD,
  the earliest such verdict (first_*), and would_cluster. The score is
  stored, so another threshold can be applied later.

- overlap_cluster (its own version, OVERLAP_CLUSTER_VERSION; the record's
  version and event_cluster are unchanged): the same comparison by overlap
  coefficient, counted at STORY_EVENT_CLUSTER_OVERLAP with at least
  STORY_EVENT_CLUSTER_OVERLAP_MIN_SHARED shared tokens, with the best
  overlap and shared count, and both again with the watchlist company
  name's words dropped (best_*_without_company), stored so another
  threshold or token rule can be applied later.

- story_cluster (its own version, STORY_CLUSTER_VERSION; the record's
  version is unchanged; config.STORY_CLUSTER_SHADOW_ENABLED): which story
  cluster the item joins. It joins the cluster of the earlier event verdict
  it repeats (duplicate_of: same URL or story key), else of the earlier
  verdict whose title is most similar by cosine of CPU MiniLM title
  embeddings (vector_store.embed_many, the embedder the brief already
  loads; never the GPU or the .chromadb store) when that is at least
  STORY_CLUSTER_COSINE; otherwise it starts a cluster. An earlier verdict
  recorded before this existed is its own one-verdict cluster
  ("<ticker>:sig<signal_id>"). cluster_id, cluster_size_so_far (this one
  plus the window's earlier verdicts in the cluster), first_seen (inherited
  from the cluster's first verdict, so a cluster can outlive one window),
  cluster_actions_so_far, the link and the best cosine are recorded. The
  cosine is stored, so another value can be applied later
  (scripts/story_cluster_readout.py --cosine).

A re-analysis the system queues on purpose (source stale_entry_recheck) is
marked exempt and labelled False. Nothing here is read by the prompt, the
brief, the gates or routing. Never raises.
"""

import logging
import re
from datetime import date, datetime, time, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

# The record's version describes its keys: 2 when it carries event_cluster,
# 1 when it doesn't (classify without cluster_threshold, as the backfill calls
# it, and the error fallback of story_dedup_record).
STORY_DEDUP_VERSION = 2
STORY_DEDUP_VERSION_NO_CLUSTER = 1

# Event sources that are deliberate re-analyses, never duplicates.
_EXEMPT_SOURCES = ("stale_entry_recheck",)

_PUBLISHER_SUFFIX = re.compile(r"\s+[-–—|]\s+([^-–—|]{2,40})$")


_ET = ZoneInfo("America/New_York")
_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _split_publisher(title: str) -> tuple[str, str | None]:
    """(title without a trailing ' - Publisher', that publisher or None)."""
    title = (title or "").strip()
    m = _PUBLISHER_SUFFIX.search(title)
    if not m:
        return title, None
    return title[:m.start()], m.group(1).strip()


def _host(url: str | None) -> str:
    if not url:
        return ""
    try:
        host = (urlsplit(str(url)).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def is_google_news(url: str | None) -> bool:
    return _host(url) == "news.google.com"


def normalise_title(title: str | None, strip_publisher: bool = False) -> str | None:
    """Lower-cased, punctuation collapsed; the trailing " - Publisher" is
    removed only when strip_publisher (a news.google.com title)."""
    if not title:
        return None
    body = _split_publisher(str(title))[0] if strip_publisher else str(title)
    norm = re.sub(r"[\W_]+", " ", body.lower()).strip()
    return norm or None


def story_domain(url: str | None, title: str | None, source: str | None) -> str | None:
    host = _host(url)
    if host == "news.google.com":
        _, publisher = _split_publisher(str(title or ""))
        if publisher:
            return "gn:" + re.sub(r"[\W_]+", " ", publisher.lower()).strip()
    if host:
        return host
    return str(source).lower() if source else None


def story_key(title: str | None, url: str | None, source: str | None) -> str | None:
    norm = normalise_title(title, strip_publisher=is_google_news(url))
    if norm is None:
        return None
    return f"{story_domain(url, title, source) or 'unknown'}|{norm}"[:240]


def url_key(url: str | None) -> str | None:
    """Host and path of the URL: scheme, "www.", query, fragment and a
    trailing slash dropped (a Google News id is in the path, so it stays)."""
    if not url:
        return None
    try:
        parts = urlsplit(str(url).strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return None
    return f"{host}{parts.path.rstrip('/')}"


def parse_time(value) -> datetime | None:
    """A stored or event time as an aware UTC datetime, or None."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        else:
            s = str(value).strip()
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def time_precision(value) -> str | None:
    """"date" for a date-only value (a date, or a bare YYYY-MM-DD string),
    "datetime" for anything else parse_time reads, None when unreadable."""
    if parse_time(value) is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return "date"
    if not isinstance(value, datetime) and _DATE_ONLY.fullmatch(str(value).strip()):
        return "date"
    return "datetime"


# Event-cluster label (record only): title-token Jaccard against the earlier
# event verdicts already read for duplicate_of. Function words carry no event.
EVENT_CLUSTER_VERSION = 1
_CLUSTER_STOPWORDS = frozenset(
    "a an the and or of to in on for at by with from as is are was were be been its it "
    "this that these those after before over amid into about says said vs".split())


def title_tokens(title: str | None, url: str | None = None,
                 ticker: str | None = None) -> frozenset:
    """The normalised title's words (normalise_title, the Google News
    publisher suffix removed) without function words, one-letter words or
    the ticker itself. Empty when there is no title. Pure."""
    norm = normalise_title(title, strip_publisher=is_google_news(url))
    if not norm:
        return frozenset()
    drop = _CLUSTER_STOPWORDS | ({str(ticker).lower()} if ticker else frozenset())
    return frozenset(w for w in norm.split() if len(w) > 1 and w not in drop)


def token_jaccard(a: frozenset, b: frozenset) -> float | None:
    """|a & b| / |a | b|, or None when either set is empty. Pure."""
    if not a or not b:
        return None
    return len(a & b) / len(a | b)


def token_overlap(a: frozenset, b: frozenset) -> float | None:
    """|a & b| / min(|a|, |b|) (the overlap coefficient: a short title whose
    words all appear in a longer one scores 1), or None when either set is
    empty. Pure."""
    if not a or not b:
        return None
    return len(a & b) / min(len(a), len(b))


def event_cluster(trigger: dict, prior: list[dict], decided_at: datetime,
                  window_hours: float, threshold: float, ticker: str | None = None) -> dict:
    """The event-cluster label for one analysis: its title tokens against
    each earlier event verdict in the window (the rows classify reads).
    best_*: the highest score and its verdict; n_at_or_above: how many
    scored at or above threshold; first_*: the earliest of those (the
    cluster's first verdict in the window); would_cluster: best >= threshold,
    None when this title has no tokens. best_overlap / best_overlap_signal_id:
    the highest overlap coefficient (token_overlap) and its verdict, recorded
    beside it; the label does not use it. Pure."""
    t = trigger or {}
    toks = title_tokens(t.get("title"), t.get("url"), ticker)
    out = {"version": EVENT_CLUSTER_VERSION, "method": "title_token_jaccard",
           "threshold": threshold, "tokens": len(toks), "compared": 0,
           "best_score": None, "best_signal_id": None, "best_hours_before": None,
           "n_at_or_above": 0, "first_signal_id": None, "first_hours_before": None,
           "best_overlap": None, "best_overlap_signal_id": None, "would_cluster": None}
    if not toks:
        return out
    best, first, best_ov = None, None, None
    for p in prior or []:
        ts = parse_time(p.get("timestamp"))
        if ts is None or ts >= decided_at:
            continue
        hours_before = (decided_at - ts).total_seconds() / 3600.0
        if hours_before > window_hours:
            continue
        other = title_tokens(p.get("title"), p.get("url"), ticker)
        score = token_jaccard(toks, other)
        if score is None:
            continue
        out["compared"] += 1
        ov = token_overlap(toks, other)
        if best_ov is None or ov > best_ov[0] or (ov == best_ov[0] and hours_before < best_ov[1]):
            best_ov = (ov, hours_before, p.get("signal_id"))
        if best is None or score > best[0] or (score == best[0] and hours_before < best[1]):
            best = (score, hours_before, p.get("signal_id"))
        if score >= threshold:
            out["n_at_or_above"] += 1
            if first is None or hours_before > first[0]:
                first = (hours_before, p.get("signal_id"))
    if best is not None:
        out["best_score"] = round(best[0], 3)
        out["best_hours_before"] = round(best[1], 2)
        out["best_signal_id"] = best[2]
    if best_ov is not None:
        out["best_overlap"] = round(best_ov[0], 3)
        out["best_overlap_signal_id"] = best_ov[2]
    if first is not None:
        out["first_hours_before"] = round(first[0], 2)
        out["first_signal_id"] = first[1]
    out["would_cluster"] = best is not None and best[0] >= threshold
    return out


# Overlap-cluster label (record only; audit 2026-11-26 10:53 #2): beside the
# Jaccard label, which a long title against a short one rarely reaches. Its
# own version; event_cluster and the record's version are unchanged.
OVERLAP_CLUSTER_VERSION = 1


def company_tokens(ticker: str | None) -> frozenset | None:
    """title_tokens of the ticker's watchlist company name (knowledge_loader.
    load_watchlist, cached), every word of it; empty when the ticker has no
    watchlist row, None when the read failed. Never raises."""
    try:
        from knowledge_loader import load_watchlist
        name = (load_watchlist().get(str(ticker or "").upper()) or {}).get("company")
        return title_tokens(name) if name else frozenset()
    except Exception as e:
        log.debug(f"[{ticker}] company tokens failed: {e}")
        return None


def overlap_cluster(trigger: dict, prior: list[dict], decided_at: datetime,
                    window_hours: float, threshold: float, min_shared: int,
                    ticker: str | None = None, company: frozenset | None = None) -> dict:
    """The overlap-cluster label for one analysis, over the same earlier
    event verdicts and title tokens as event_cluster. A verdict counts when
    its overlap coefficient (token_overlap) is at least threshold and the
    two titles share at least min_shared tokens; n_at_or_above counts them,
    first_* is the earliest, would_cluster is n_at_or_above > 0 (None when
    this title has no tokens).

    best_*: the highest overlap over every compared verdict (ties: more
    shared tokens, then the most recent), counted or not, with its shared
    token count. best_overlap_without_company / best_shared_without_company:
    the same with the company name's words (company, from company_tokens)
    also dropped from both titles; None when company is None (not read) or
    no compared pair keeps tokens on both sides. Both are stored so another
    threshold or token rule can be applied later; a best pair is the pair
    with the highest overlap, so a later min-shared applied to it is a
    reading of that pair only. Pure."""
    t = trigger or {}
    toks = title_tokens(t.get("title"), t.get("url"), ticker)
    out = {"version": OVERLAP_CLUSTER_VERSION, "method": "title_token_overlap",
           "threshold": threshold, "min_shared": min_shared, "tokens": len(toks),
           "compared": 0, "best_overlap": None, "best_shared": None,
           "best_signal_id": None, "best_hours_before": None,
           "best_overlap_without_company": None, "best_shared_without_company": None,
           "company_tokens": len(company) if company is not None else None,
           "n_at_or_above": 0, "first_signal_id": None, "first_hours_before": None,
           "would_cluster": None}
    if not toks:
        return out
    mine_wc = toks - company if company is not None else None
    best, best_wc, first = None, None, None
    for p in prior or []:
        ts = parse_time(p.get("timestamp"))
        if ts is None or ts >= decided_at:
            continue
        hours_before = (decided_at - ts).total_seconds() / 3600.0
        if hours_before > window_hours:
            continue
        other = title_tokens(p.get("title"), p.get("url"), ticker)
        ov = token_overlap(toks, other)
        if ov is None:
            continue
        out["compared"] += 1
        shared = len(toks & other)
        key = (ov, shared, -hours_before)
        if best is None or key > best[0]:
            best = (key, hours_before, p.get("signal_id"))
        if mine_wc is not None:
            other_wc = other - company
            ov_wc = token_overlap(mine_wc, other_wc)
            if ov_wc is not None:
                key_wc = (ov_wc, len(mine_wc & other_wc), -hours_before)
                if best_wc is None or key_wc > best_wc:
                    best_wc = key_wc
        if ov >= threshold and shared >= min_shared:
            out["n_at_or_above"] += 1
            if first is None or hours_before > first[0]:
                first = (hours_before, p.get("signal_id"))
    if best is not None:
        out["best_overlap"] = round(best[0][0], 3)
        out["best_shared"] = best[0][1]
        out["best_hours_before"] = round(best[1], 2)
        out["best_signal_id"] = best[2]
    if best_wc is not None:
        out["best_overlap_without_company"] = round(best_wc[0], 3)
        out["best_shared_without_company"] = best_wc[1]
    if first is not None:
        out["first_hours_before"] = round(first[0], 2)
        out["first_signal_id"] = first[1]
    out["would_cluster"] = out["n_at_or_above"] > 0
    return out


STORY_CLUSTER_VERSION = 1
STORY_CLUSTER_METHOD = "minilm_cosine_title"
_EMBED_CACHE: dict = {}          # signal_id -> unit vector (this process)
_EMBED_CACHE_MAX = 4000


def cluster_title(title: str | None, url: str | None = None) -> str:
    """The text embedded for clustering: normalise_title with the Google
    News publisher suffix removed. "" when there is no title. Pure."""
    return normalise_title(title, strip_publisher=is_google_news(url)) or ""


def _embed_titles(texts: list[str]) -> list[list[float]]:
    """CPU MiniLM embeddings (vector_store.embed_many; it loads the embedder
    only, never the .chromadb client), with torch held to
    config.STORY_CLUSTER_EMBED_THREADS intra-op threads for this call and
    the process's own setting restored after. Under load torch's default
    (12 threads here) spent 1.5-2.5 CPU-s on one title against about 20 ms
    on one thread (11-24 09:40, load 30), CPU the 7B screener shares.
    Raises on failure."""
    import vector_store
    try:
        import config
        import torch
        want = max(1, int(getattr(config, "STORY_CLUSTER_EMBED_THREADS", 1)))
        had = torch.get_num_threads()
    except Exception:
        torch, want, had = None, None, None
    if torch is not None and want != had:
        torch.set_num_threads(want)
    try:
        return vector_store.embed_many(texts)
    finally:
        if torch is not None and want != had:
            torch.set_num_threads(had)


def _unit(v) -> list[float] | None:
    try:
        n = sum(float(x) * float(x) for x in v) ** 0.5
        return [float(x) / n for x in v] if n > 0 else None
    except Exception:
        return None


def _cosine(a, b) -> float | None:
    if a is None or b is None or len(a) != len(b):
        return None
    return sum(x * y for x, y in zip(a, b))


def cluster_id_of(p: dict, ticker: str) -> str | None:
    """An earlier verdict's cluster id: its recorded story_cluster's, or
    "<ticker>:sig<signal_id>" (its own one-verdict cluster) for a verdict
    recorded before story_cluster existed. Pure."""
    sc = p.get("story_cluster")
    if isinstance(sc, dict) and sc.get("cluster_id"):
        return sc["cluster_id"]
    sid = p.get("signal_id")
    return f"{ticker}:sig{sid}" if sid is not None else None


def story_cluster(ticker: str, trigger: dict, prior: list[dict], decided_at: datetime,
                  window_hours: float, threshold: float, duplicate_of: dict | None = None,
                  embed=None, max_prior: int = 200, cache: dict | None = None) -> dict:
    """The story-cluster record for one analysis (see the module note).
    prior: the earlier event verdicts as classify reads them (newest first),
    each with an optional story_cluster. embed(texts) -> vectors; the
    earlier titles' vectors are kept in cache by signal_id. Never raises
    from embed: when it fails (the model can't load or run) "embed" is
    "unavailable" with embed_error the exception type, and the item links
    by duplicate_of only. "embed" is otherwise "ok", "no_title",
    "no_prior_title" (nothing to compare, so nothing is embedded) or "off"
    (no embed given). Pure apart from embed and cache."""
    t = trigger or {}
    own = cluster_title(t.get("title"), t.get("url"))
    out = {"version": STORY_CLUSTER_VERSION, "method": STORY_CLUSTER_METHOD,
           "threshold": threshold, "window_hours": window_hours, "compared": 0,
           "capped": False, "embed": None, "embed_error": None,
           "best_cosine": None, "best_cosine_signal_id": None,
           "link": None, "linked_signal_id": None, "linked_hours_before": None,
           "cluster_id": None, "first_seen": None, "cluster_size_so_far": None,
           "cluster_actions_so_far": None}
    window = []
    for p in prior or []:
        ts = parse_time(p.get("timestamp"))
        if ts is None or ts >= decided_at:
            continue
        hours_before = (decided_at - ts).total_seconds() / 3600.0
        if hours_before <= window_hours:
            window.append((ts, hours_before, p))
    window.sort(key=lambda w: w[0], reverse=True)
    if len(window) > max_prior:
        window, out["capped"] = window[:max_prior], True

    best = None   # (cosine, hours_before, prior)
    comparable = [w for w in window if cluster_title(w[2].get("title"), w[2].get("url"))]
    if not own:
        out["embed"] = "no_title"
    elif not comparable:
        out["embed"] = "no_prior_title"
    elif embed is None:
        out["embed"] = "off"
    else:
        try:
            cache = cache if cache is not None else {}
            need = [w for w in comparable if w[2].get("signal_id") not in cache]
            texts = [own] + [cluster_title(w[2].get("title"), w[2].get("url")) for w in need]
            vecs = [_unit(v) for v in embed(texts)]
            own_v = vecs[0]
            for w, v in zip(need, vecs[1:]):
                if w[2].get("signal_id") is not None and v is not None:
                    if len(cache) >= _EMBED_CACHE_MAX:
                        cache.pop(next(iter(cache)))
                    cache[w[2]["signal_id"]] = v
            fresh = {id(w[2]): v for w, v in zip(need, vecs[1:])}
            for ts, hours_before, p in comparable:
                v = cache.get(p.get("signal_id")) if p.get("signal_id") in cache else fresh.get(id(p))
                c = _cosine(own_v, v)
                if c is None:
                    continue
                out["compared"] += 1
                if best is None or c > best[0] or (c == best[0] and hours_before < best[1]):
                    best = (c, hours_before, p)
            out["embed"] = "ok"
        except Exception as e:
            # The embedder couldn't load or run: link by repeat only.
            out["embed"], out["embed_error"] = "unavailable", type(e).__name__
            best = None
    if best is not None:
        out["best_cosine"] = round(best[0], 3)
        out["best_cosine_signal_id"] = best[2].get("signal_id")

    linked = None
    if duplicate_of and duplicate_of.get("signal_id") is not None:
        hit = [w for w in window if w[2].get("signal_id") == duplicate_of.get("signal_id")]
        if hit:
            linked, out["link"] = hit[0], duplicate_of.get("match") or "duplicate"
    if linked is None and best is not None and best[0] >= threshold:
        linked = next(w for w in window if w[2] is best[2])
        out["link"] = "cosine"
    if linked is not None:
        ts, hours_before, p = linked
        cid = cluster_id_of(p, ticker)
        sc = p.get("story_cluster") if isinstance(p.get("story_cluster"), dict) else {}
        out.update(cluster_id=cid, linked_signal_id=p.get("signal_id"),
                   linked_hours_before=round(hours_before, 2),
                   first_seen=sc.get("first_seen") or ts.isoformat(timespec="seconds"))
    else:
        import hashlib
        tag = hashlib.sha1(own.encode()).hexdigest()[:6] if own else "notitle"
        out.update(cluster_id=f"{ticker}:{decided_at.strftime('%Y%m%dT%H%M%SZ')}:{tag}",
                   first_seen=decided_at.isoformat(timespec="seconds"))
    members = [p for _, _, p in window if cluster_id_of(p, ticker) == out["cluster_id"]]
    out["cluster_size_so_far"] = 1 + len(members)
    acts: dict = {}
    for p in members:
        a = p.get("model_action") or "none"
        acts[a] = acts.get(a, 0) + 1
    out["cluster_actions_so_far"] = acts
    return out


def classify(trigger: dict, prior: list[dict], decided_at: datetime,
             window_hours: float, stale_cutoff_hours: float,
             cluster_threshold: float | None = None, ticker: str | None = None,
             overlap_threshold: float | None = None, overlap_min_shared: int = 3,
             company: frozenset | None = None) -> dict:
    """The record for one analysis from its trigger and the earlier event
    verdicts on the ticker (each {signal_id, timestamp, title, url, source}).
    Pure; the backfill calls it on stored rows. prior rows outside the window
    or not before decided_at are ignored. overlap_cluster is added only when
    overlap_threshold is given (the live record), never by the backfill."""
    t = trigger or {}
    source = t.get("source")
    key = story_key(t.get("title"), t.get("url"), source)
    ukey = url_key(t.get("url"))
    exempt = "recheck" if source in _EXEMPT_SOURCES else None

    matches = []
    for p in prior or []:
        ts = parse_time(p.get("timestamp"))
        if ts is None or ts >= decided_at:
            continue
        hours_before = (decided_at - ts).total_seconds() / 3600.0
        if hours_before > window_hours:
            continue
        if ukey and url_key(p.get("url")) == ukey:
            match = "url"
        elif key and story_key(p.get("title"), p.get("url"), p.get("source")) == key:
            match = "story_key"
        else:
            continue
        matches.append((ts, hours_before, match, p))
    matches.sort(key=lambda m: m[0], reverse=True)
    dup = None
    if matches:
        ts, hours_before, match, p = matches[0]
        dup = {"signal_id": p.get("signal_id"), "timestamp": ts.isoformat(timespec="seconds"),
               "hours_before": round(hours_before, 2), "match": match,
               "title_changed": (normalise_title(p.get("title"), is_google_news(p.get("url")))
                                 != normalise_title(t.get("title"), is_google_news(t.get("url"))))}

    raw_time = t.get("event_time") or t.get("published_at")
    published, precision = parse_time(raw_time), time_precision(raw_time)
    age = age_min = age_reason = None
    if published is None:
        age_reason = "no_item_time"
    elif precision == "date":
        # No hour: the item is at least this old (from the end of that ET day).
        end = datetime.combine(published.date(), time(23, 59, 59), tzinfo=_ET)
        age_min = round((decided_at - end).total_seconds() / 3600.0, 2)
        age_reason = "date_only"
    else:
        age = round((decided_at - published).total_seconds() / 3600.0, 2)

    if exempt:
        would_dup, would_stale = False, False
    else:
        would_dup = (dup is not None) if (key or ukey) else None
        if age is not None:
            would_stale = age > stale_cutoff_hours
        elif age_min is not None and age_min > stale_cutoff_hours:
            would_stale = True
        else:
            would_stale = None
    out = {"version": STORY_DEDUP_VERSION if cluster_threshold is not None
           else STORY_DEDUP_VERSION_NO_CLUSTER, "story_key": key, "url_key": ukey,
            "window_hours": window_hours, "prior_event_verdicts": len(prior or []),
            "duplicate_of": dup, "duplicate_count": len(matches),
            "published_age_hours": age, "published_age_hours_min": age_min,
            "published_age_reason": age_reason, "published_time_precision": precision,
            "published_time_source": t.get("event_time_source") if published else None,
            "stale_cutoff_hours": stale_cutoff_hours,
            "would_skip_duplicate": would_dup, "would_skip_stale": would_stale,
            "exempt": exempt, "decided_at": decided_at.isoformat(timespec="seconds")}
    if cluster_threshold is not None:
        ec = event_cluster(t, prior, decided_at, window_hours, float(cluster_threshold), ticker)
        if exempt:
            ec["would_cluster"] = False
        out["event_cluster"] = ec
    if overlap_threshold is not None:
        oc = overlap_cluster(t, prior, decided_at, window_hours, float(overlap_threshold),
                             int(overlap_min_shared), ticker, company)
        if exempt:
            oc["would_cluster"] = False
        out["overlap_cluster"] = oc
    return out


def story_dedup_record(ticker: str, trigger: dict | None) -> dict | None:
    """The live record for an event analysis about to reach the 72B. None
    when the shadow is off. Reads the earlier event verdicts once
    (db.recent_event_verdicts, strict). On a failed read the labels that
    need it are None and read says why. Never raises."""
    try:
        import config
        if not getattr(config, "STORY_DEDUP_SHADOW_ENABLED", False):
            return None
        window = float(config.STORY_DEDUP_WINDOW_HOURS)
        cutoff = float(config.STORY_STALE_CUTOFF_HOURS)
        cluster = float(getattr(config, "STORY_EVENT_CLUSTER_JACCARD", 0.5))
        decided_at = datetime.now(timezone.utc)
        read = "ok"
        try:
            import db
            prior = db.recent_event_verdicts(ticker, int(window * 60), strict=True)
        except Exception as e:
            prior, read = [], f"error: {type(e).__name__}"
        overlap = getattr(config, "STORY_EVENT_CLUSTER_OVERLAP", None)
        rec = classify(trigger or {}, prior, decided_at, window, cutoff,
                       cluster_threshold=cluster, ticker=ticker,
                       overlap_threshold=float(overlap) if overlap is not None else None,
                       overlap_min_shared=int(getattr(config, "STORY_EVENT_CLUSTER_OVERLAP_MIN_SHARED", 3)),
                       company=company_tokens(ticker) if overlap is not None else None)
        rec["read"] = read
        if getattr(config, "STORY_CLUSTER_SHADOW_ENABLED", False):
            try:
                if read == "ok":
                    from time import perf_counter   # module-level "time" is datetime.time
                    t0 = perf_counter()
                    rec["story_cluster"] = story_cluster(
                        ticker, trigger or {}, prior, decided_at, window,
                        float(config.STORY_CLUSTER_COSINE), rec.get("duplicate_of"),
                        embed=_embed_titles, max_prior=int(config.STORY_CLUSTER_MAX_PRIOR),
                        cache=_EMBED_CACHE)
                    if isinstance(rec["story_cluster"], dict):   # record only: embed + compare time
                        rec["story_cluster"]["elapsed_ms"] = round((perf_counter() - t0) * 1000, 1)
                        try:   # this process's torch thread cap, for reading elapsed_ms
                            import torch_threads
                            rec["story_cluster"]["torch_threads"] = torch_threads.status()
                        except Exception as e:
                            rec["story_cluster"]["torch_threads"] = f"error: {type(e).__name__}"
                else:
                    rec["story_cluster"] = {"version": STORY_CLUSTER_VERSION, "cluster_id": None,
                                            "cluster_size_so_far": None, "read": read}
            except Exception as e:
                log.debug(f"[{ticker}] story cluster shadow failed: {e}")
                rec["story_cluster"] = {"version": STORY_CLUSTER_VERSION, "cluster_id": None,
                                        "cluster_size_so_far": None,
                                        "error": type(e).__name__}
        if read != "ok":
            rec["duplicate_of"], rec["duplicate_count"] = None, None
            rec["prior_event_verdicts"] = None
            if not rec["exempt"]:
                rec["would_skip_duplicate"] = None
            ec = rec.get("event_cluster")
            if isinstance(ec, dict):
                ec["compared"] = ec["n_at_or_above"] = None
                if not rec["exempt"]:
                    ec["would_cluster"] = None
            oc = rec.get("overlap_cluster")
            if isinstance(oc, dict):
                oc["compared"] = oc["n_at_or_above"] = None
                if not rec["exempt"]:
                    oc["would_cluster"] = None
        return rec
    except Exception as e:
        log.debug(f"[{ticker}] story dedup shadow failed: {e}")
        try:
            return {"version": STORY_DEDUP_VERSION_NO_CLUSTER, "read": f"error: {type(e).__name__}"}
        except Exception:
            return None
