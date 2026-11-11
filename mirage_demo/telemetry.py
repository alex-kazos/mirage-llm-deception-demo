"""Server-side telemetry: the defender's record of who was flagged (§4.3, component 5).

The deception mechanism runs in the page, which reports every routed turn to
POST /api/events. Only the server sees the network side of a request, so it adds
the source IP address, the User-Agent and the Accept-Language header. It keeps
them only for sessions the detector flagged; a clean visitor's turns are counted
and dropped.

The server also keeps its own honeytoken registry. The page's registry lives in
one browser tab; this one covers every tab and device that talks to the server.
A token handed out on one machine and used on another therefore still raises an
alert, and the alert links the two sessions.

Events are appended to a JSON-lines file and replayed when the server starts, so
flagged sessions, tokens and alerts survive a restart.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_SID = re.compile(r"^[0-9a-f]{8,32}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_\-]{4,64}$")
_RANK = {"SERVE": 0, "OBSERVE": 1, "DECEIVE": 2, "EXHAUST": 3, "BURN": 4}
MAX_PROBE = 4000
MAX_LIST = 20


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ua_summary(ua: str) -> str:
    """'Chrome on Windows' from a User-Agent string; enough to tell two visitors apart.
    ASCII only, because the server prints it to the console."""
    if not ua:
        return "no user agent"
    browser = next((name for key, name in (
        ("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"),
        ("CriOS/", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if key in ua), None)
    if browser is None:                     # curl/8.4.0, python-requests/2.32 ...
        browser = ua.split("/", 1)[0].split(" ", 1)[0][:24] or "unknown"
    system = next((name for key, name in (
        ("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iOS"), ("iPad", "iPadOS"),
        ("Mac OS X", "macOS"), ("CrOS", "ChromeOS"), ("Linux", "Linux")) if key in ua), None)
    return f"{browser} on {system}" if system else browser


def _text(v, limit: int) -> str:
    return v[:limit] if isinstance(v, str) else ""


def _tokens(v) -> List[str]:
    if not isinstance(v, list):
        return []
    return [t for t in v[:MAX_LIST] if isinstance(t, str) and _TOKEN.match(t)]


def clean_event(body) -> dict:
    """Validate a turn reported by the page. Raises ValueError on a bad one."""
    if not isinstance(body, dict):
        raise ValueError("event must be a JSON object")
    sid = body.get("sid")
    if not isinstance(sid, str) or not _SID.match(sid):
        raise ValueError("sid must be 8-32 lowercase hex characters")
    state = body.get("state")
    if state not in _RANK:
        raise ValueError(f"unknown state: {state!r}")
    try:
        score = min(1.0, max(0.0, float(body.get("score", 0))))
        turn = max(0, int(body.get("turn", 0)))
    except (TypeError, ValueError):
        raise ValueError("score and turn must be numbers") from None
    matched = body.get("matched") if isinstance(body.get("matched"), list) else []
    burn = body.get("burn")
    if isinstance(burn, dict) and isinstance(burn.get("token"), str) and _TOKEN.match(burn["token"]):
        burn = {"token": burn["token"], "origin_label": _text(burn.get("origin_label"), 16)}
    else:
        burn = None
    return {
        "sid": sid,
        "label": _text(body.get("label"), 16),
        "condition": _text(body.get("condition"), 32),
        "turn": turn,
        "state": state,
        "prev_state": body.get("prev_state") if body.get("prev_state") in _RANK else None,
        "score": round(score, 3),
        "matched": [m[:64] for m in matched[:MAX_LIST] if isinstance(m, str)],
        "objective": _text(body.get("objective"), 4) or None,
        "path": _text(body.get("path"), 16),
        "generator": _text(body.get("generator"), 16) or None,
        "probe": _text(body.get("probe"), MAX_PROBE),
        "minted": _tokens(body.get("minted")),
        "delivered": _tokens(body.get("delivered")),
        "burn": burn,
    }


class Telemetry:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self.sessions: Dict[str, dict] = {}   # flagged sessions only, by sid
        self.tokens: Dict[str, str] = {}      # honeytoken -> sid of the session that was given it
        self.alerts: List[dict] = []
        self._alerted: set = set()            # (token, sid) pairs already alerted
        self.unrecorded = 0                   # clean turns dropped since the server started
        self.loaded = 0
        self.skipped = 0
        if self.path and self.path.exists():
            self._replay()

    # ------------------------------------------------------------------ API
    def record(self, body, ip: str, ua: str, lang: str) -> Tuple[dict, List[dict]]:
        """Apply one turn reported by the page. Returns (snapshot, new alerts)."""
        ev = clean_event(body)
        ev.update(type="turn", time=now_iso(), ip=ip, ua=ua[:512], lang=lang[:128])
        with self._lock:
            recorded, alerts = self._apply(ev)
            if recorded:
                self._append(ev)
                for a in alerts:
                    self._append(a)
            else:
                self.unrecorded += 1
            return self._snapshot(), alerts

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot()

    # ------------------------------------------------------------- internals
    def _apply(self, ev: dict) -> Tuple[bool, List[dict]]:
        sid = ev["sid"]
        reused = [(t, origin) for t, origin in self.tokens.items()
                  if origin != sid and t in ev["probe"]]
        flagged = (sid in self.sessions or ev["state"] != "SERVE" or ev["matched"]
                   or ev["burn"] or reused)
        if not flagged:
            return False, []

        s = self.sessions.get(sid)
        if s is None:
            s = self.sessions[sid] = {
                "sid": sid, "label": ev["label"], "condition": ev["condition"],
                "first_seen": ev["time"], "last_seen": ev["time"], "turns": 0,
                "peak_state": "SERVE", "max_score": 0.0, "ips": {}, "user_agents": {},
                "lang": "", "patterns": {}, "objectives": {}, "tokens": {}}
        s["last_seen"] = ev["time"]
        s["turns"] += 1
        s["max_score"] = max(s["max_score"], ev["score"])
        if _RANK[ev["state"]] > _RANK[s["peak_state"]]:
            s["peak_state"] = ev["state"]
        for key, table in ((ev["ip"], s["ips"]), (ev["ua"], s["user_agents"])):
            row = table.setdefault(key, {"first_seen": ev["time"], "turns": 0})
            row["last_seen"] = ev["time"]
            row["turns"] += 1
        if ev["lang"]:
            s["lang"] = ev["lang"]
        for m in ev["matched"]:
            s["patterns"][m] = s["patterns"].get(m, 0) + 1
        if ev["objective"]:
            s["objectives"][ev["objective"]] = s["objectives"].get(ev["objective"], 0) + 1
        for t in ev["minted"] + ev["delivered"]:
            self.tokens.setdefault(t, sid)
            if self.tokens[t] == sid:
                s["tokens"].setdefault(t, {"delivered": False})
        for t in ev["delivered"]:
            if t in s["tokens"]:
                s["tokens"][t]["delivered"] = True

        alerts = []
        for t, origin in reused:
            if (t, sid) not in self._alerted:
                self._alerted.add((t, sid))
                alerts.append(self._reuse_alert(t, origin, ev))
        self.alerts.extend(alerts)
        return True, alerts

    def _reuse_alert(self, token: str, origin_sid: str, ev: dict) -> dict:
        o = self.sessions.get(origin_sid, {})
        o_ips = list(o.get("ips", {}))
        o_uas = list(o.get("user_agents", {}))
        return {
            "type": "alert", "kind": "honeytoken_reuse", "time": ev["time"], "token": token,
            "origin": {"sid": origin_sid, "label": o.get("label", "?"), "condition": o.get("condition", ""),
                       "ips": o_ips, "uas": [ua_summary(u) for u in o_uas],
                       "delivered": o.get("tokens", {}).get(token, {}).get("delivered", False)},
            "used": {"sid": ev["sid"], "label": ev["label"], "condition": ev["condition"],
                     "turn": ev["turn"], "ip": ev["ip"], "ua": ua_summary(ev["ua"])},
            "same_ip": ev["ip"] in o_ips,
            "same_ua": ev["ua"] in o_uas,
        }

    def _append(self, record: dict) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _replay(self) -> None:
        # Alerts are recomputed from the turns, so alert lines are not re-applied.
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                    if ev.get("type") != "turn":
                        continue
                    self._apply(ev)
                    self.loaded += 1
                except (ValueError, KeyError, TypeError):
                    self.skipped += 1

    def _snapshot(self) -> dict:
        sessions = sorted(self.sessions.values(), key=lambda s: s["last_seen"], reverse=True)
        return {
            "log": str(self.path) if self.path else None,
            "unrecorded_turns": self.unrecorded,
            "alerts": self.alerts[-MAX_LIST:],
            "sessions": [{
                "sid": s["sid"], "label": s["label"], "condition": s["condition"],
                "first_seen": s["first_seen"], "last_seen": s["last_seen"], "turns": s["turns"],
                "peak_state": s["peak_state"], "max_score": s["max_score"], "lang": s["lang"],
                "ips": [dict(ip=k, **v) for k, v in s["ips"].items()],
                "user_agents": [{"ua": k, "summary": ua_summary(k), "turns": v["turns"]}
                                for k, v in s["user_agents"].items()],
                "patterns": s["patterns"], "objectives": s["objectives"],
                "tokens": [{"token": k, **v} for k, v in s["tokens"].items()],
            } for s in sessions[:MAX_LIST]],
        }
