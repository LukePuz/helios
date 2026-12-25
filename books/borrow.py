"""IBKR's public stock-loan file: indicative borrow fee and shares available
per US stock (FTP, the documented public login, no account data sent).

The file is a snapshot that IBKR replaces through the day and does not
archive, so a day that was not fetched can't be filled in later. FEERATE is
the annual fee in percent; it is indicative, not a quote for an order.
AVAILABLE is a share count, or ">10000000" for more than ten million.
"""

from __future__ import annotations

import ftplib
import io
import logging
import math
import time

log = logging.getLogger(__name__)

HOSTS = ("ftp2.interactivebrokers.com", "ftp3.interactivebrokers.com")
FILE = "usa.txt"
_USER = "shortstock"          # public login, empty password
TIMEOUT_S = 20.0              # per socket operation
DEADLINE_S = 60.0             # whole fetch, all hosts
MAX_BYTES = 20_000_000


def fetch(hosts=HOSTS, timeout: float = TIMEOUT_S, deadline: float = DEADLINE_S) -> str:
    """The file's text from the first host that answers. Raises the last
    error when none does. A transfer still running at the deadline is
    dropped, so a server that trickles bytes can't hold the task."""
    err: Exception | None = None
    end = time.monotonic() + deadline
    for host in hosts:
        if time.monotonic() >= end:
            break
        buf = io.BytesIO()

        def take(chunk, buf=buf):
            if time.monotonic() >= end:
                raise TimeoutError(f"{FILE} not read within {deadline:.0f}s")
            if buf.tell() + len(chunk) > MAX_BYTES:
                raise ValueError(f"{FILE} is larger than {MAX_BYTES} bytes")
            buf.write(chunk)

        try:
            with ftplib.FTP(host, timeout=timeout) as f:
                f.login(_USER, "")
                f.retrbinary(f"RETR {FILE}", take)
            return buf.getvalue().decode("latin-1")
        except (OSError, EOFError, ValueError, ftplib.Error) as e:
            err = e
            log.warning(f"borrow file from {host} failed: {type(e).__name__}: {e}")
    raise err if err else RuntimeError("no host given")


def _num(s: str) -> float | None:
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def parse(text: str) -> tuple[str | None, dict[str, dict]]:
    """(the file's own timestamp, {symbol: {fee, available, capped}}). A row
    with no numeric fee ("NA") is kept with fee None. A file without its
    "#EOF|n" line, or with another row count, is refused (cut off)."""
    asof, rows, header, end = None, {}, None, None
    n = 0
    for line in text.splitlines():
        if line.startswith("#BOF"):
            asof = " ".join(line.split("|")[1:3]) or None
        elif line.startswith("#SYM"):
            header = line[1:].split("|")
        elif line.startswith("#EOF"):
            end = _num(line.split("|")[1]) if "|" in line else None
        elif line and header:
            n += 1
            r = dict(zip(header, line.split("|")))
            av = (r.get("AVAILABLE") or "").strip()
            shares = _num(av.lstrip(">"))
            rows[r["SYM"].strip()] = {
                "fee": _num(r.get("FEERATE")),
                "available": int(shares) if shares is not None else None,
                "capped": av.startswith(">")}
    if header is None or end is None or int(end) != n:
        raise ValueError(f"borrow file incomplete: {n} rows, end line {end}")
    return asof, rows


def symbol(ticker: str) -> str:
    """The file writes share classes with a space (BRK B)."""
    return ticker.strip().upper().replace(".", " ").replace("-", " ")


def snapshot(tickers, text: str) -> dict:
    """The record for these tickers: rates [fee, available, capped] per
    ticker, and the ones the file doesn't list."""
    asof, rows = parse(text)
    rates, missing = {}, []
    for t in sorted(set(tickers)):
        r = rows.get(symbol(t))
        if r is None:
            missing.append(t)
        else:
            rates[t] = [r["fee"], r["available"], r["capped"]]
    return {"file_asof": asof, "file_rows": len(rows), "rates": rates, "not_listed": missing}
