"""Record only: a salted hash-commitment log of each analyst verdict.

Design: helios-research/09 Research Site/hash-log-design.md (v1, private
layer only). After a verdict is built, analyst._commit_log_enqueue hands the
verdict, the exact prompt and the trigger to this module's own bounded queue
(no I/O on the verdict path, a deep copy of the verdict dict is the only work).
One daemon thread per process builds the records and writes them. Nothing
here is read by the prompt, the brief, the gates or routing, and nothing here
raises into the caller. Off by default (config.HASH_COMMIT_LOG_ENABLED):
switched off, nothing is queued and no directory is created.

Held positions in the private store (lead decision, 2026-12-05): held-review
events (plan-level, earnings and periodic position reviews, dip watch) carry
held status and plan levels in their own title and text, so the SITUATION
BRIEF and EVENT CONTENT segments archived in raw/ and the trigger in
records/ can show that a name is held and its plan levels. Accepted: the
store is private (0600/0700, local only) and holds the same facts as the DB.
Any reveal must never publish event title or text for held-review paths
(crew._HELD_REVIEW_PATHS); the YOUR TRACK RECORD segment (aggregate
closed-trade stats) is archived too and is likewise not for publication.

What is built per verdict
  private_record  schema "helios-private-record/1": the full verdict dict,
                  the trigger, the full 64-hex SHA-256 of the prompt, build
                  provenance shas, and the inputs manifest (one entry per
                  prompt segment: name, SHA-256(salt_m + bytes) and, for
                  non-account segments only, the byte count and the plain
                  SHA-256 that names its archive file (raw_sha256); account
                  segments carry name and salted sha256 only; the event
                  segment also carries source, url, publish time, ingest time).
                  prompt_sha256 (SHA-256 of the whole prompt) cannot be
                  re-verified from local files, by design: the full prompt
                  and the account segments are never written to disk.
  commitment      SHA-256(b"helios-commit-v1\\n" + salt + canonical_json)
                  with a fresh 32-byte salt per record (secrets.token_bytes).
  public line     {"v":1,"seq":N,"t":"...Z","p":"<private commitment>",
                  "i":"<inputs manifest sha256>","b":"<prompt_template_full_sha>",
                  "h":"<sha256 of the previous public line's bytes, newline included>"}
                  No ticker, no action, no size, price or account figure.
                  The design's separate public_record layer (allowlist
                  projection, leak scan) and its commitment are NOT built
                  here: this is the private layer only, so "p" commits the
                  private record.

Canonical JSON (frozen by the "helios-private-record/1" schema): UTF-8, no
whitespace, keys sorted by code point, every string NFC-normalised, escapes
only for ", \\ and U+0000..U+001F (lowercase \\u00xx), everything else raw.
No floats: a float becomes a string rounded half-even to 6 decimals
("0.620000"); an int is a bare integer; NaN/inf or a lone surrogate refuses
the record (counted). datetimes become ISO strings, other unknown objects
str().

Storage (root = config.HASH_COMMIT_LOG_DIR, expanduser; dirs 0700, files 0600
except public/log.jsonl 0644):
  records/YYYY-MM-DD.jsonl  one private line per record: record_id, seq, the
                            salts (hex), the exact canonical JSON string that
                            was hashed, the commitment. One file per UTC day.
  raw/<sha[:2]>/<sha256>    the exact bytes of each NON-account prompt segment,
                            content-addressed (written once). Account
                            segments (CURRENT PORTFOLIO, ACCOUNT STATE,
                            POSITION CONTEXT) and the full prompt are never
                            written to disk: the manifest keeps only the
                            account segments' salted SHA-256 (no raw hash,
                            no byte count). The full prompt is therefore not
                            reconstructable from the archive.
  public/log.jsonl          the public lines, append-only.
  state/lock                flock file serialising seq assignment.
Several processes write (celery workers): under an exclusive flock on
state/lock a writer reads the last public line, takes seq = last seq + 1 and
h = sha256(last line bytes), writes + fsyncs the private line, then appends +
fsyncs the public line. Source of truth for seq and the chain is the public
log itself, so no counter file can drift. A crash between the private and
public write leaves a private line with no public line (its seq is reused by
the next record; the orphan is detectable by seq/record_id and never
published). A record that cannot be written is counted, never retried; a
public log that ends in a fragment with no newline (torn write) gets a
newline appended and a WARNING before the next line; a lock not won within
LOCK_WAIT_S drops the record (counted).

Chain verification rule: h of line N = SHA-256 of the exact bytes of the
previous physical line (every line with at least one byte before its newline,
parseable or not; a torn fragment is terminated with a newline and hashed like
any line, including a whitespace-only one, so h never skips a physical line).
seq is checked only over lines that parse as JSON and must rise by exactly 1.
If none of the last 64 KiB of a non-empty public log parses, the record is
refused (WARNING, ERRORS["chain"], dropped) rather than restarting seq at 1.
A private line and its public line are matched by commitment (private "commitment"
== public "p"), not by position. Existing records/*.jsonl are chmod'ed 0600 and
public/log.jsonl 0644 at the first write of a process.

Join key (to the signals row): the private record carries "join":
{"signal_id", "prompt_sha", "ticker", "status"}. signal_id is
verdict.provenance.signal_id (the signals row id, set after db.log_signal
writes the row; None if that write failed); prompt_sha is the 12-hex
provenance.prompt_sha stored on the same row. A failed analysis
(status "failed") carries the ANALYST_FAILED row's id. The public line has no
join key; join via seq -> records/<day>.jsonl (record_id, seq) -> join.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import unicodedata
import uuid
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal

log = logging.getLogger(__name__)

DOMAIN = b"helios-commit-v1\n"
SCHEMA = "helios-private-record/1"
QUEUE_MAX = 200
DRAIN_S = 5.0
FLOAT_PLACES = Decimal("0.000001")
DEFAULT_DIR = "~/helios-private/commitlog"
# Prompt sections whose text is account data: kept in the private archive,
# but the manifest carries no byte count for them (design 7.2 point 5).
ACCOUNT_SEGMENTS = ("CURRENT PORTFOLIO", "ACCOUNT STATE", "POSITION CONTEXT")
LOCK_WAIT_S = 5.0

DROPPED = {"queue_full": 0, "dead_thread": 0, "at_exit": 0}
ERRORS = {"refused": 0, "write": 0, "enqueue": 0, "lock": 0, "chain": 0,
          "account_header_skipped": 0}
_LOCK_FD = None          # fd of state/lock while this process holds it
_CHMODDED = set()        # roots whose existing files were chmod'ed this process

_QUEUE = None
_WORKER = None          # (pid, thread)
_LOCK = threading.Lock()   # guards starting the thread; reset in a forked child


def _after_fork() -> None:
    global _LOCK, _QUEUE, _WORKER, _LOCK_FD
    _LOCK, _QUEUE, _WORKER = threading.Lock(), None, None
    if _LOCK_FD is not None:           # a copy of the parent's held lock fd
        try:
            os.close(_LOCK_FD)
        except OSError:
            pass
        _LOCK_FD = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _warn(kind: str, msg: str) -> None:
    """WARNING for the 1st, 10th, 100th and every 1000th error of a kind."""
    n = ERRORS.get(kind, 0)
    if n in (1, 10, 100) or (n and n % 1000 == 0):
        log.warning(f"commit log {kind} error #{n}: {msg}")


# ------------------------------------------------------------ canonical JSON

def _norm_str(s: str) -> str:
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("lone surrogate")
    return unicodedata.normalize("NFC", s)


def _plain(o):
    """Reduce to JSON types by the canonical rules (no floats, NFC strings)."""
    if o is None or isinstance(o, bool):
        return o
    if isinstance(o, int):
        return int(o)
    if isinstance(o, float):
        if math.isnan(o) or math.isinf(o):
            raise ValueError("NaN or Infinity")
        return str(Decimal(repr(o)).quantize(FLOAT_PLACES, rounding=ROUND_HALF_EVEN))
    if isinstance(o, Decimal):
        if not o.is_finite():
            raise ValueError("NaN or Infinity")
        return str(o.quantize(FLOAT_PLACES, rounding=ROUND_HALF_EVEN))
    if isinstance(o, str):
        return _norm_str(o)
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, (bytes, bytearray)):
        return bytes(o).hex()
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            nk = _norm_str(k if isinstance(k, str) else str(k))
            if nk in out:
                raise ValueError(f"duplicate key after normalisation: {nk!r}")
            out[nk] = _plain(v)
        return out
    if isinstance(o, (list, tuple)):
        return [_plain(v) for v in o]
    if isinstance(o, (set, frozenset)):
        return sorted((_plain(v) for v in o), key=lambda x: json.dumps(x, sort_keys=True))
    if hasattr(o, "item"):                     # numpy scalar
        return _plain(o.item())
    return _norm_str(str(o))


def canonical_json(obj) -> bytes:
    """The exact bytes that are hashed. Raises ValueError on NaN/inf or a
    lone surrogate."""
    return json.dumps(_plain(obj), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def commitment(salt: bytes, canonical: bytes) -> str:
    return hashlib.sha256(DOMAIN + salt + canonical).hexdigest()


# ------------------------------------------------------------ segmenting

_HEADER = re.compile(r"^=== (.+?) ===$")
_MEMORY = "RELEVANT HISTORICAL CONTEXT"
# Header names from context_engine.assemble_brief (+ ingestion.macro /
# polygon_stream) and the analyst template. A line shaped like a header but
# not starting with one of these (event or news text) never splits.
_KNOWN = ("SITUATION BRIEF", "EVENT CONTENT", "CURRENT PORTFOLIO", "ACCOUNT STATE",
          "POSITION CONTEXT", "PRICE STRUCTURE", "PRICE HISTORY", "FUNDAMENTALS",
          "OPTIONS FLOW", "UPCOMING CATALYST CALENDAR", "CURRENT MACRO ENVIRONMENT",
          _MEMORY, "RELATED SYMBOLS IN WATCHLIST", "YOUR TRACK RECORD",
          "PORTFOLIO PHILOSOPHY", "SECTOR THESIS", "MARKET REGIME", "CANDIDATE DETAILS",
          "YOUR TASK", "ADDITIONAL REQUIRED FIELD")
_TECH = re.compile(r"^[A-Z0-9.\-]{1,10} TECHNICALS$")
# Headers that end the memory block (its items may open with any other header,
# e.g. a stored "=== CURRENT MACRO ENVIRONMENT ===").
_MEMORY_END = ("RELATED SYMBOLS IN WATCHLIST", "YOUR TASK", "ADDITIONAL REQUIRED FIELD")


def _known_name(n: str):
    """The allowlisted prefix of a header name (no ticker), or None."""
    if _TECH.match(n):
        return "TECHNICALS"
    for k in _KNOWN:
        if n.startswith(k):
            return k
    return None


def segment_prompt(prompt: str) -> list:
    """Split the prompt at allowlisted '=== NAME ===' lines into
    [(name, text)], name normalised to its prefix (no ticker). The texts
    concatenate back to the prompt byte for byte. Inside the memory block only
    _MEMORY_END headers and account headers split (an account header always
    splits, so a fake memory header in event text cannot swallow one). Text before the first header is 'preamble'."""
    segs = []
    name, buf = "preamble", []
    for line in prompt.splitlines(keepends=True):
        m = _HEADER.match(line.rstrip("\r\n"))
        k = _known_name(m.group(1)) if m else None
        if k and name == _MEMORY and k not in _MEMORY_END and k not in ACCOUNT_SEGMENTS:
            k = None
        if k:
            if buf:
                segs.append((name, "".join(buf)))
            name, buf = k, []
        buf.append(line)
    if buf:
        segs.append((name, "".join(buf)))
    return segs


# ------------------------------------------------------------ storage

def _enabled() -> bool:
    try:
        import config
        return bool(getattr(config, "HASH_COMMIT_LOG_ENABLED", False))
    except Exception:
        return False


def _root() -> str:
    try:
        import config
        d = getattr(config, "HASH_COMMIT_LOG_DIR", None) or DEFAULT_DIR
    except Exception:
        d = DEFAULT_DIR
    return os.path.expanduser(d)


def _mkdir(path: str, fix_mode: bool = True) -> None:
    """Create path and any missing parents with mode 0700 (umask-proof). An
    existing directory at or below the root is chmod'ed to 0700 too."""
    if os.path.isdir(path):
        if fix_mode and (os.stat(path).st_mode & 0o777) != 0o700:
            os.chmod(path, 0o700)
        return
    parent = os.path.dirname(path.rstrip("/"))
    if parent and not os.path.isdir(parent):
        _mkdir(parent, fix_mode=False)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        return
    os.chmod(path, 0o700)


def _write_all(fd: int, data: bytes) -> None:
    """os.write until every byte is written (a short write is continued; a
    zero return raises)."""
    mv = memoryview(data)
    while mv:
        n = os.write(fd, mv)
        if not n:
            raise OSError("short write: os.write returned 0")
        mv = mv[n:]


def _archive(root: str, data: bytes) -> str:
    """Write data content-addressed under raw/<sha[:2]>/<sha>; return the sha.
    An existing file is left alone."""
    sha = hashlib.sha256(data).hexdigest()
    d = os.path.join(root, "raw", sha[:2])
    _mkdir(d)
    p = os.path.join(d, sha)
    if not os.path.exists(p):
        tmp = f"{p}.{os.getpid()}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            if os.path.getsize(tmp) != len(data):
                raise OSError("archive file size mismatch")
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return sha


def _append(path: str, line: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, mode)
    try:
        _write_all(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


class ChainError(Exception):
    pass


def _tail_state(path: str):
    """(last physical line bytes with its newline, last valid seq) of the
    public log, or (b"", 0) when empty. A trailing fragment with no newline (a
    torn write) is terminated with a newline and a WARNING; it is a line for
    the chain but not for seq. Raises ChainError when the file is non-empty
    and no line in its last 64 KiB parses."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if not size:
                return b"", 0
            f.seek(max(0, size - 65536))
            tail = f.read()
    except FileNotFoundError:
        return b"", 0
    if not tail.endswith(b"\n"):
        log.warning(f"commit log: {path} ends in a fragment with no newline; terminating it")
        _append(path, b"\n", 0o644)
        tail += b"\n"
    lines = [ln for ln in tail.splitlines(keepends=True) if ln != b"\n"]
    for ln in reversed(lines):
        try:
            return lines[-1], int(json.loads(ln)["seq"])
        except Exception:
            continue
    raise ChainError(f"no parseable line in the last 64 KiB of {path}")


def _chmod_existing(root: str) -> None:
    if root in _CHMODDED:
        return
    _CHMODDED.add(root)
    import glob
    for pat, mode in ((os.path.join(root, "records", "*.jsonl"), 0o600),
                      (os.path.join(root, "public", "log.jsonl"), 0o644)):
        for f in glob.glob(pat):
            try:
                if (os.stat(f).st_mode & 0o777) != mode:
                    os.chmod(f, mode)
            except OSError:
                pass


# ------------------------------------------------------------ the record

def _has_account_header(text: str) -> bool:
    for line in text.splitlines():
        m = _HEADER.match(line)
        if m and m.group(1).startswith(ACCOUNT_SEGMENTS):
            return True
    return False


def build_manifest(prompt: str, trigger, salt_m: bytes, ingested_at: str, root: str | None = None) -> list:
    """One entry per prompt segment. With root, the exact bytes of each
    non-account segment are archived (content-addressed), named by
    raw_sha256. Account segments (ACCOUNT_SEGMENTS) are never archived and
    carry only the salted sha256: no raw hash, no byte count."""
    trig = trigger if isinstance(trigger, dict) else {}
    entries = []
    for name, text in segment_prompt(prompt):
        data = text.encode("utf-8", "surrogatepass")
        e = {"name": name, "sha256": hashlib.sha256(salt_m + data).hexdigest()}
        if name not in ACCOUNT_SEGMENTS and _has_account_header(text):
            ERRORS["account_header_skipped"] += 1       # belt and braces: never archive
            account = True
        else:
            account = name in ACCOUNT_SEGMENTS
        if not account:
            e["bytes"] = len(data)
            e["raw_sha256"] = _archive(root, data) if root else hashlib.sha256(data).hexdigest()
        if name == "EVENT CONTENT":
            e["meta"] = {"source": trig.get("source"), "url": trig.get("url"),
                         "title": trig.get("title"),
                         "published_at": trig.get("published_at") or trig.get("event_time"),
                         "ingested_at": trig.get("ingested_at") or ingested_at,
                         "ingested_at_basis": "trigger" if trig.get("ingested_at") else "analyst_hook"}
        entries.append(e)
    return entries


def run_job(job: dict, root: str | None = None) -> dict | None:
    """Build and write one record. Returns the public line dict, or None when
    the record was refused or could not be written (counted). Never raises."""
    try:
        root = root or _root()
        result = job["result"]
        prompt = job["prompt"] or ""
        prov = result.get("provenance") if isinstance(result, dict) else None
        prov = prov if isinstance(prov, dict) else {}
        _mkdir(root)
        for d in ("records", "public", "state", "raw"):
            _mkdir(os.path.join(root, d))
        _chmod_existing(root)
        salt = secrets.token_bytes(32)
        salt_m = secrets.token_bytes(32)
        record_id = str(uuid.uuid4())
        prompt_bytes = prompt.encode("utf-8", "surrogatepass")
        manifest = build_manifest(prompt, job.get("trigger"), salt_m, job["queued_at"], root)
        manifest_json = canonical_json(manifest)
        record = {"schema": SCHEMA, "record_id": record_id, "decided_at": job["queued_at"],
                  "status": job.get("status", "verdict"),
                  "join": {"signal_id": prov.get("signal_id"), "prompt_sha": prov.get("prompt_sha"),
                           "ticker": result.get("ticker") if isinstance(result, dict) else None,
                           "status": job.get("status", "verdict")},
                  "verdict": result, "trigger": job.get("trigger"),
                  "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
                  "inputs_manifest": manifest,
                  "build": {k: prov.get(k) for k in (
                      "code_sha", "model_digest", "prompt_template_sha",
                      "prompt_template_full_sha", "brief_template_full_sha",
                      "addon_template_sha", "prompt_db_queries_sha", "config_env_sha")}}
        try:
            canon = canonical_json(record)
        except ValueError as e:
            ERRORS["refused"] += 1
            _warn("refused", f"record refused: {e}")
            return None
        c = commitment(salt, canon)
        now = datetime.now(timezone.utc)
        log_path = os.path.join(root, "public", "log.jsonl")
        priv_path = os.path.join(root, "records", f"{now.strftime('%Y-%m-%d')}.jsonl")
        global _LOCK_FD
        lock_fd = _LOCK_FD = os.open(os.path.join(root, "state", "lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        ERRORS["lock"] += 1
                        _warn("lock", f"lock not won in {LOCK_WAIT_S}s; record dropped")
                        return None
                    time.sleep(0.01)
            try:
                prev, last_seq = _tail_state(log_path)
            except ChainError as e:
                ERRORS["chain"] += 1
                _warn("chain", f"{e}; record dropped")
                return None
            seq = last_seq + 1
            line = {"v": 1, "seq": seq, "t": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "p": c,
                    "i": hashlib.sha256(manifest_json).hexdigest(),
                    "b": prov.get("prompt_template_full_sha"),
                    "h": hashlib.sha256(prev).hexdigest() if prev else "0" * 64}
            priv = {"record_id": record_id, "seq": seq, "commitment": c,
                    "salt": salt.hex(), "salt_manifest": salt_m.hex(),
                    "canonical_json": canon.decode("utf-8")}
            _append(priv_path, (json.dumps(priv, sort_keys=True) + "\n").encode(), 0o600)
            _append(log_path, (json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n").encode(), 0o644)
        finally:
            _LOCK_FD = None
            os.close(lock_fd)       # closing releases the flock
        return line
    except Exception as e:
        ERRORS["write"] += 1
        _warn("write", f"{type(e).__name__}: {e}")
        return None


# ------------------------------------------------------------ the lane

def _worker(q) -> None:
    while True:
        job = q.get()
        try:
            run_job(job)
        except Exception as e:
            log.debug(f"commit log job failed: {e}")
        finally:
            q.task_done()


def enqueue(candidate, trigger, prompt, result, status: str = "verdict") -> bool:
    """Queue one verdict. Off (config.HASH_COMMIT_LOG_ENABLED false): returns
    False at once, nothing queued, no directory made. No I/O otherwise; the
    verdict dict is deep-copied so later mutation cannot change the record.
    Returns False when dropped. Never raises."""
    global _QUEUE, _WORKER
    try:
        if not _enabled():
            return False
        import queue
        job = {"result": copy.deepcopy(result), "trigger": copy.deepcopy(trigger),
               "prompt": prompt, "status": status, "queued_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        with _LOCK:
            w = _WORKER
            if _QUEUE is None or w is None or w[0] != os.getpid() or not w[1].is_alive():
                import atexit
                if _QUEUE is not None and w is not None and w[0] == os.getpid():
                    DROPPED["dead_thread"] += _QUEUE.qsize()
                _QUEUE = queue.Queue(maxsize=QUEUE_MAX)
                t = threading.Thread(target=_worker, args=(_QUEUE,), name="commit-log", daemon=True)
                t.start()
                _WORKER = (os.getpid(), t)
                atexit.register(drain_now)
            q = _QUEUE
        try:
            q.put_nowait(job)
            return True
        except queue.Full:
            DROPPED["queue_full"] += 1
            if DROPPED["queue_full"] in (1, 10, 100) or DROPPED["queue_full"] % 1000 == 0:
                log.warning(f"commit log queue full: {DROPPED['queue_full']} records dropped")
            return False
    except Exception as e:
        ERRORS["enqueue"] += 1
        _warn("enqueue", f"{type(e).__name__}: {e}")
        return False


def drain_now(timeout_s: float = DRAIN_S) -> int:
    """At a process's exit: let the thread finish for up to timeout_s, then
    drop what is still queued (counted in DROPPED["at_exit"]; returned).
    Only this process's own queue. Never raises."""
    import queue
    try:
        w, q = _WORKER, _QUEUE
        if q is None or w is None or w[0] != os.getpid():
            return 0
        end = time.monotonic() + timeout_s
        while q.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.05)
        n = 0
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break
            q.task_done()
            n += 1
        DROPPED["at_exit"] += n
        return n
    except Exception as e:
        log.debug(f"commit log drain failed: {e}")
        return 0
