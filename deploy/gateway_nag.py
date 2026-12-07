"""Repeat-until-approved alert for a pending IBKR login (Luke, 2026-12-06,
via Jarvis bus #573: a pending IB Key approval is a trade blocker, so it
pages his phone every few minutes until the gateway is up, then once more
to say it is up; no quiet hours).

Run every 2 minutes, around the clock, by the user timer
deploy/systemd/user/helios-gateway-nag.timer. Each run:
  - the gateway's API port listening: if this script had paged since the
    port went down, one "approved, gateway up" message and the state is
    cleared; otherwise nothing.
  - not listening: the first closed run only records down_since (a restart
    closes the port for a minute or two); every later run sends one
    high-priority page while ibc-live is active (a login waiting on 2FA).
    With the gateway service stopped it pages too, but says so.
With logs/.gateway_nag_off present (a planned multi-day stop) nothing is
sent and the state is cleared. Pages go to Telegram (the watchdog's sender and chat) and, when NTFY_URL is
set in the environment, to that ntfy topic with priority high. State lives
in logs/gateway_nag.json. Nothing else is read or changed. Never raises."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
STATE = _HERE.parent / "logs" / "gateway_nag.json"
# A planned stop of the gateway for days (a pause): touch this file and the
# pager stays silent while it exists; delete it to resume. The watchdog's
# own (throttled) gateway alert still runs.
OFF_MARKER = _HERE.parent / "logs" / ".gateway_nag_off"
# A marker older than this is ignored (a forgotten one would otherwise leave
# the gateway uncovered after a pause ends).
OFF_MARKER_MAX_DAYS = 7


def _load(path: Path = STATE) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _save(state: dict, path: Path = STATE) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(path)
    except Exception:
        pass


def _ntfy(text: str, title: str, priority: str = "high") -> bool:
    url = os.getenv("NTFY_URL", "").strip()
    if not url:
        return False
    try:
        import requests
        r = requests.post(url, data=text.encode("utf-8"), timeout=10,
                          headers={"Title": title, "Priority": priority, "Tags": "rotating_light"})
        return bool(getattr(r, "ok", False))
    except Exception:
        return False


def decide(listening: bool, service_active: bool, state: dict, now: datetime) -> tuple[str | None, dict]:
    """(message or None, new state). Pure."""
    if listening:
        if state.get("pages"):
            mins = None
            try:
                mins = round((now - datetime.fromisoformat(state["down_since"])).total_seconds() / 60)
            except Exception:
                pass
            return (f"✅ IBKR gateway approved, API port up"
                    + (f" (was down about {mins} min, {state['pages']} pages)" if mins is not None
                       else "") + ". Paging stopped."), {}
        return None, {}
    if not state.get("down_since"):
        return None, {"down_since": now.isoformat(), "pages": 0}
    n = int(state.get("pages") or 0) + 1
    what = ("is waiting on a login (most likely the IB Key / 2FA approval). Open IBKR Mobile "
            "and approve; if nothing is pending there, restart ibc-live with Luke present."
            if service_active else
            "service is STOPPED. Start it (sudo systemctl start ibc-live.service), then approve "
            "the IB Key request in IBKR Mobile.")
    msg = (f"🚨 IBKR gateway {what} Trading is blocked until the API port is up. "
           f"Page {n}; repeats every 2 min until approved.")
    return msg, {**state, "pages": n, "attempt_at": now.isoformat()}


def _marker_active(now_ts: float | None = None) -> bool:
    """OFF_MARKER exists and is at most OFF_MARKER_MAX_DAYS old. Never raises."""
    try:
        import time
        if not OFF_MARKER.exists():
            return False
        age_d = ((now_ts or time.time()) - OFF_MARKER.stat().st_mtime) / 86400
        return age_d <= OFF_MARKER_MAX_DAYS
    except Exception:
        return False


def main() -> int:
    try:
        if _marker_active():
            _save({})
            return 0
        # The watchdog import loads config and the watchlist; its "row not
        # parsed" warnings (knowledge_loader) would fill this log every 2 min.
        import logging
        logging.getLogger("knowledge_loader").setLevel(logging.ERROR)
        import watchdog as wd
        service = wd._gateway_service_name()
        listening = wd._ibkr_port_reachable()
        active = wd._service_is_active(service)
        state = _load()
        msg, new = decide(listening, active, state, datetime.now(timezone.utc))
        if msg:
            ok = wd._send_telegram(msg)
            ok_n = _ntfy(msg, "IBKR gateway" if not listening else "IBKR gateway up",
                         "high" if not listening else "default")
            wd._say(f"[gateway_nag] {'sent' if ok else 'telegram failed'}"
                    f"{', ntfy' if ok_n else ''}: {msg}")
            # last_page (which the watchdog defers to) only on a delivered
            # page: a pager whose sends fail must not silence the watchdog.
            if (ok or ok_n) and not listening:
                new["last_page"] = new.get("attempt_at")
            else:
                new.pop("last_page", None)
        _save(new)
    except Exception as e:
        print(f"[gateway_nag] failed: {type(e).__name__}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
