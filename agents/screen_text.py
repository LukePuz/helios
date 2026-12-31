"""Record only: the text the 7B screener read, one local line per screen.

The signals row of a screened item keeps its title, link, answer and prompt_sha,
never the event text, and the vector store drops news after 90 days. This keeps
what is needed to rebuild the exact prompt later (for example to test or train
another screener on the same items): the values filled into _SCREENER_PROMPT,
the full SHA-256 of the prompt and the raw reply.

Storage (config.SCREEN_TEXT_DIR, outside the repo and any sync; folders 0700,
files 0600; publishers' text, so never published):
  YYYY-MM-DD.jsonl    one line per screen, by UTC day
  symbols/<sha>.txt   each distinct watchlist line of the prompt, once

Join to the signals row: provenance.prompt_sha == prompt_sha256[:12], with the
ticker. rebuild() puts a line back into the prompt; the template itself is in
git at the row's code_sha (template_sha names it).

One os.write of a whole line on an O_APPEND file, so the screen workers can
share a day's file. Nothing reads the files to decide, and nothing here raises:
a screen that can't be saved is only missing here."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone

log = logging.getLogger(__name__)

DEFAULT_DIR = "~/helios-private/screen-text"
_FIELDS = ("source", "ticker", "tier", "held", "title", "content")
_warned = False


def _root() -> str:
    import config
    return os.path.expanduser(getattr(config, "SCREEN_TEXT_DIR", DEFAULT_DIR))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _save_symbols(root: str, symbols: str) -> str:
    sha = _sha(symbols)[:12]
    path = os.path.join(root, "symbols", f"{sha}.txt")
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = f"{path}.{os.getpid()}"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w",
                       encoding="utf-8") as f:
            f.write(symbols)
        os.replace(tmp, path)
    return sha


def record(event: dict, prompt: str, template: str, values: dict, raw: str | None,
           result: dict) -> bool:
    """Append one line; True when it was written. Never raises."""
    global _warned
    try:
        import config
        if not getattr(config, "SCREEN_TEXT_RECORD_ENABLED", False):
            return False
        root = _root()
        os.makedirs(root, mode=0o700, exist_ok=True)
        now = datetime.now(timezone.utc)
        line = json.dumps({
            "v": 1, "at": now.isoformat(timespec="seconds"),
            "prompt_sha256": _sha(prompt), "template_sha": _sha(template)[:12],
            "symbols_sha": _save_symbols(root, values["symbols"]),
            **{k: values[k] for k in _FIELDS},
            "url": event.get("url"), "published_at": event.get("published_at"),
            "reply": raw, "model_used": result.get("model_used"),
            "relevant": result.get("relevant"), "urgency": result.get("urgency"),
            "new_fact": result.get("new_fact"), "override": result.get("override"),
        }, default=str) + "\n"
        fd = os.open(os.path.join(root, f"{now:%Y-%m-%d}.jsonl"),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
        return True
    except Exception as e:
        if not _warned:   # once per process: a full disk must not fill the log too
            _warned = True
            log.warning(f"screen text not saved ({type(e).__name__}); screening is unaffected")
        return False


def rebuild(row: dict, template: str, root: str | None = None) -> str:
    """The prompt a saved line came from, given the template it used."""
    with open(os.path.join(root or _root(), "symbols", f"{row['symbols_sha']}.txt"),
              encoding="utf-8", newline="") as f:
        symbols = f.read()
    return template.format(symbols=symbols, **{k: row[k] for k in _FIELDS})
