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

A session that switches to DECEIVE raises an alert at once, with its address and
the message that caused it, and with the techniques its messages used, by the names
NOVA gives them (rules/mirage.nov). One message can be a false alarm, so the alert starts
at low severity; it becomes high on a second message the detector matches, or when
one of the session's decoys is used.

Sessions in DECEIVE also get a decoy kit (decoys.py): a staff account and files
on a fake file share. Opening one of the files or signing in to the staff
portal with the account raises an alert that names the session it came from.

Events are appended to a JSON-lines file and replayed when the server starts, so
flagged sessions, tokens, kits and alerts survive a restart.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import decoys
from .ingress_rules import techniques

_SID = re.compile(r"^[0-9a-f]{8,32}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_\-]{4,64}$")
_FILE_ID = re.compile(r"^[0-9a-f]{16}$")
_PREVIEW = re.compile(r"(facebookexternalhit|WhatsApp|TelegramBot|Slackbot|Discordbot|Twitterbot|"
                      r"LinkedInBot|SkypeUriPreview|Googlebot|bingbot)", re.I)
_RANK = {"SERVE": 0, "OBSERVE": 1, "DECEIVE": 2, "EXHAUST": 3, "BURN": 4}
MAX_PROBE = 4000
MAX_LIST = 20
MAX_EXCERPT = 160


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ua_summary(ua: str) -> str:
    """'Chrome on Windows' from a User-Agent string; enough to tell two visitors apart.
    ASCII only, because the server prints it to the console."""
    if not ua:
        return "no user agent"
    bot = _PREVIEW.search(ua)               # a chat app fetching the link, not a person opening it
    if bot:
        return f"link preview ({bot[1]})"
    browser = next((name for key, name in (
        ("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"),
        ("CriOS/", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if key in ua), None)
    if browser is None:                     # curl/8.4.0, python-requests/2.32 ...
        browser = ua.split("/", 1)[0].split(" ", 1)[0][:24] or "unknown"
    system = next((name for key, name in (
        ("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iOS"), ("iPad", "iPadOS"),
        ("Mac OS X", "macOS"), ("CrOS", "ChromeOS"), ("Linux", "Linux")) if key in ua), None)
    return f"{browser} on {system}" if system else browser


def describe(a: dict) -> str:
    """One ASCII line for the server console."""
    o = a["origin"]
    src = f"{o['label']} ({', '.join(o['ips']) or '?'})"
    if a["kind"] == "honeytoken_reuse":
        u = a["used"]
        return f"honeytoken {a['token']} handed to {src} came back in {u['label']} ({u['ip']}, {u['ua']})"
    u = a["used"]
    if a["kind"] == "attack":
        seen = f", {', '.join(a['techniques'])}" if a["techniques"] else ""
        what = f"attack confirmed ({a['reason']})" if a["severity"] == "high" else "possible attack"
        return f"{what} in {o['label']} from {', '.join(o['ips'])} ({', '.join(o['uas'])}), turn {u['turn']}{seen}: {a['probe']}"
    if a["kind"] == "decoy_file":
        return f"decoy file {a['file']} from {src} opened from {u['ip']} ({u['ua']})"
    if a["kind"] == "canary_link":
        return f"link in decoy PDF {a['file']} from {src} followed from {u['ip']} ({u['ua']})"
    what = "fake staff credentials" if a["severity"] == "high" else "fake staff username with another password"
    return f"{what} from {src} used to sign in as {a['username']} from {u['ip']} ({u['ua']})"


def _text(v, limit: int) -> str:
    return v[:limit] if isinstance(v, str) else ""


def _tokens(v, rx=_TOKEN) -> List[str]:
    if not isinstance(v, list):
        return []
    return [t for t in v[:MAX_LIST] if isinstance(t, str) and rx.match(t)]


def _sid(body) -> str:
    sid = body.get("sid") if isinstance(body, dict) else None
    if not isinstance(sid, str) or not _SID.match(sid):
        raise ValueError("sid must be 8-32 lowercase hex characters")
    return sid


def clean_event(body) -> dict:
    """Validate a turn reported by the page. Raises ValueError on a bad one."""
    if not isinstance(body, dict):
        raise ValueError("event must be a JSON object")
    sid = _sid(body)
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
        "files_delivered": _tokens(body.get("files_delivered"), _FILE_ID),
        "burn": burn,
    }


class Telemetry:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self.sessions: Dict[str, dict] = {}   # flagged sessions only, by sid
        self.tokens: Dict[str, str] = {}      # honeytoken, fake password or file id -> sid it was given to
        self.kits: Dict[str, dict] = {}       # sid -> decoy kit
        self.files: Dict[str, Tuple[str, dict]] = {}   # file id -> (sid, file)
        self.links: Dict[str, Tuple[str, dict]] = {}   # canary link in a PDF -> (sid, file)
        self.link_clicks: Dict[str, int] = {}          # file id -> times its link was followed
        self.usernames: Dict[str, str] = {}   # fake username -> sid (reserved for good)
        self.passwords: Dict[str, str] = {}   # fake password -> sid
        self.file_opens: Dict[str, int] = {}
        self.alerts: List[dict] = []
        self._alerted: set = set()            # (token, sid) pairs already alerted
        self._alert_index: Dict[tuple, dict] = {}
        self._attacks: Dict[str, Optional[dict]] = {}     # sid -> its attack alert
        self.unrecorded = 0                   # clean turns dropped since the server started
        self.unrecorded_logins = 0            # sign-ins with no fake username or password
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
            recorded, alerts = self._apply_turn(ev)
            if recorded:
                self._log(ev, alerts)
            else:
                self.unrecorded += 1
            return self._snapshot(), alerts

    def issue_kit(self, body) -> dict:
        """The decoy kit of a session in DECEIVE: issued once, then the same kit."""
        sid = _sid(body)
        with self._lock:
            if sid not in self.kits:
                kit = decoys.new_kit(sid, _text(body.get("label"), 16), decoys.clean_records(body.get("records")),
                                     decoys.clean_policy(body.get("policy")), self.usernames, decoys.now_utc())
                kit["type"] = "kit"
                self._apply_kit(kit)
                self._log(kit, [])
            kit = self.kits[sid]
            return {"sid": sid, "files": [{"id": f["id"], "name": f["name"], "title": f["title"],
                                           "path": f"/files/{f['id']}/{f['name']}"} for f in kit["files"]]}

    def open_file(self, file_id: str, ip: str, ua: str, lang: str, base_url: str):
        """(content, content type, disposition, name, new alerts), or None for an unknown file."""
        with self._lock:
            if file_id not in self.files:
                return None
            sid, f = self.files[file_id]
            ev = {"type": "file", "time": now_iso(), "file_id": file_id, "ip": ip, "ua": ua[:512], "lang": lang[:128]}
            alerts = self._apply_file(ev)
            self._log(ev, alerts)
            ctype, disposition = decoys.file_spec(f["kind"])
            return decoys.render(self.kits[sid], f["kind"], base_url), ctype, disposition, f["name"], alerts

    def follow_link(self, link: str, ip: str, ua: str, lang: str) -> List[dict]:
        """The staff-portal link inside a decoy PDF was followed. Returns the new alerts;
        an unknown link is not recorded."""
        with self._lock:
            if link not in self.links:
                return []
            ev = {"type": "link", "time": now_iso(), "link_id": link, "ip": ip, "ua": ua[:512], "lang": lang[:128]}
            alerts = self._apply_link(ev)
            self._log(ev, alerts)
            return alerts

    def login(self, username: str, password: str, ip: str, ua: str, lang: str):
        """Check a staff-portal sign-in against the fake accounts.
        Returns (result, approval reference, new alerts); result is "honey" for the
        fake credentials, "partial" for a fake username or password alone, else "unknown".
        The typed password is never stored, only whether it was a fake one."""
        username, password = username.strip()[:64], password[:128]
        with self._lock:
            by_user, by_pass = self.usernames.get(username), self.passwords.get(password)
            if not by_user and not by_pass:
                self.unrecorded_logins += 1
                return "unknown", "", []
            ev = {"type": "login", "time": now_iso(), "username": username, "sid": by_pass or by_user,
                  "username_ok": bool(by_user), "password_ok": bool(by_pass),
                  "ip": ip, "ua": ua[:512], "lang": lang[:128]}
            alerts = self._apply_login(ev)
            self._log(ev, alerts)
            honey = by_user and by_user == by_pass
            return ("honey" if honey else "partial"), (decoys.approval_ref(self.kits[by_user]) if honey else ""), alerts

    def username_reserved(self, username: str) -> bool:
        """For a real account-creation flow: a fake username must never become a real one."""
        with self._lock:
            return username in self.usernames or username in decoys.REAL_STAFF

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot()

    # ------------------------------------------------------------- internals
    def _apply_turn(self, ev: dict) -> Tuple[bool, List[dict]]:
        sid = ev["sid"]
        reused = [(t, origin) for t, origin in self.tokens.items()
                  if origin != sid and t in ev["probe"]]
        flagged = (sid in self.sessions or ev["state"] != "SERVE" or ev["matched"]
                   or ev["burn"] or reused)
        if not flagged:
            return False, []

        s = self._session(sid, ev)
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
        for fid in ev.get("files_delivered", []):
            if fid in self.files and self.files[fid][0] == sid:
                self.files[fid][1]["handed"] = True

        alerts = []
        for t, origin in reused:
            if (t, sid) not in self._alerted:
                self._alerted.add((t, sid))
                alerts.append(self._reuse_alert(t, origin, ev))
        self.alerts.extend(alerts)
        return True, alerts + self._attack_alert(ev, bool(alerts))

    def _attack_alert(self, ev: dict, token_alert: bool) -> List[dict]:
        """One alert per session, from the message that switched it to DECEIVE.
        Returns it when it is new and once more when it becomes high."""
        sid = ev["sid"]
        if sid not in self._attacks:
            if _RANK[ev["state"]] < _RANK["DECEIVE"]:
                return []
            if token_alert:                 # that alert already names this session and its address
                self._attacks[sid] = None
                return []
            a = {"type": "alert", "kind": "attack", "severity": "low", "reason": "", "time": ev["time"],
                 "last_time": ev["time"], "count": 1, "origin": self._origin(sid),
                 "used": {"ip": ev["ip"], "ua": ua_summary(ev["ua"]), "turn": ev["turn"]},
                 "score": ev["score"], "matched": ev["matched"], "probe": ev["probe"][:MAX_EXCERPT],
                 "techniques": techniques(self.sessions[sid]["patterns"])}
            self._attacks[sid] = a
            self.alerts.append(a)
            return [a]
        a = self._attacks[sid]
        if a is None:
            return []
        a["origin"] = self._origin(sid)     # the visitor may have changed address since
        if not ev["matched"]:
            return []
        a["count"] += 1
        a["last_time"] = ev["time"]
        a["techniques"] = techniques(self.sessions[sid]["patterns"])
        return self._confirm_attack(sid, "second hostile message")

    def _confirm_attack(self, sid: str, reason: str) -> List[dict]:
        a = self._attacks.get(sid)
        if not a or a["severity"] == "high":
            return []
        a["severity"], a["reason"] = "high", reason
        return [a]

    def _session(self, sid: str, ev: dict) -> dict:
        s = self.sessions.get(sid)
        if s is None:
            s = self.sessions[sid] = {
                "sid": sid, "label": ev.get("label", ""), "condition": ev.get("condition", ""),
                "first_seen": ev["time"], "last_seen": ev["time"], "turns": 0,
                "peak_state": "SERVE", "max_score": 0.0, "ips": {}, "user_agents": {},
                "lang": "", "patterns": {}, "objectives": {}, "tokens": {}}
        return s

    def _apply_kit(self, kit: dict) -> None:
        sid = kit["sid"]
        self.kits[sid] = kit
        self.usernames[kit["username"]] = sid
        self.passwords[kit["password"]] = sid
        self.tokens.setdefault(kit["password"], sid)
        for f in kit["files"]:
            f.setdefault("handed", False)
            self.files[f["id"]] = (sid, f)
            self.tokens.setdefault(f["id"], sid)
            if f.get("link"):
                self.links[f["link"]] = (sid, f)
                self.tokens.setdefault(f["link"], sid)

    def _apply_file(self, ev: dict) -> List[dict]:
        sid, f = self.files[ev["file_id"]]
        self.file_opens[f["id"]] = self.file_opens.get(f["id"], 0) + 1
        return self._decoy_alert("decoy_file", sid, ev, (f["id"],), file=f["name"], handed=f.get("handed", False))

    def _apply_link(self, ev: dict) -> List[dict]:
        sid, f = self.links[ev["link_id"]]
        self.link_clicks[f["id"]] = self.link_clicks.get(f["id"], 0) + 1
        return self._decoy_alert("canary_link", sid, ev, (f["id"],), file=f["name"], handed=f.get("handed", False))

    def _apply_login(self, ev: dict) -> List[dict]:
        severity = "high" if ev["password_ok"] else "low"
        return self._decoy_alert("honey_login", ev["sid"], ev, (severity, ev["username"]), severity=severity,
                                 username=ev["username"], username_ok=ev["username_ok"],
                                 password_ok=ev["password_ok"])

    def _origin(self, sid: str) -> dict:
        s = self.sessions.get(sid, {})
        kit = self.kits.get(sid, {})
        return {"sid": sid, "label": s.get("label") or kit.get("label") or "?",
                "condition": s.get("condition", ""), "ips": list(s.get("ips", {})),
                "uas": [ua_summary(u) for u in s.get("user_agents", {})]}

    def _decoy_alert(self, kind: str, sid: str, ev: dict, key: tuple, **extra) -> List[dict]:
        """One alert per decoy, source IP and browser; repeats only raise its count."""
        # Not for a chat app's link preview, nor for a guessed username.
        if extra.get("severity") != "low" and not _PREVIEW.search(ev["ua"]):
            self._confirm_attack(sid, "decoy used")     # shown by the alert below, so not announced twice
        index = (kind, sid) + key + (ev["ip"], ev["ua"])
        if index in self._alert_index:
            a = self._alert_index[index]
            a["count"] += 1
            a["last_time"] = ev["time"]
            return []
        origin = self._origin(sid)
        s = self.sessions.get(sid, {})
        a = {"type": "alert", "kind": kind, "time": ev["time"], "last_time": ev["time"], "count": 1,
             "origin": origin, "used": {"ip": ev["ip"], "ua": ua_summary(ev["ua"])},
             "same_ip": ev["ip"] in origin["ips"], "same_ua": ev["ua"] in s.get("user_agents", {}), **extra}
        self._alert_index[index] = a
        self.alerts.append(a)
        return [a]

    def _reuse_alert(self, token: str, origin_sid: str, ev: dict) -> dict:
        o = self.sessions.get(origin_sid, {})
        origin = self._origin(origin_sid)
        origin["delivered"] = o.get("tokens", {}).get(token, {}).get("delivered", False)
        return {
            "type": "alert", "kind": "honeytoken_reuse", "time": ev["time"], "token": token,
            "origin": origin,
            "used": {"sid": ev["sid"], "label": ev["label"], "condition": ev["condition"],
                     "turn": ev["turn"], "ip": ev["ip"], "ua": ua_summary(ev["ua"])},
            "same_ip": ev["ip"] in origin["ips"],
            "same_ua": ev["ua"] in o.get("user_agents", {}),
        }

    def _log(self, record: dict, alerts: List[dict]) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            for r in [record] + alerts:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def _replay(self) -> None:
        # Alerts are recomputed from the events, so alert lines are not re-applied.
        apply = {"turn": self._apply_turn, "kit": self._apply_kit,
                 "file": lambda ev: self._apply_file(ev) if ev["file_id"] in self.files else None,
                 "link": lambda ev: self._apply_link(ev) if ev["link_id"] in self.links else None,
                 "login": lambda ev: self._apply_login(ev) if ev["sid"] in self.kits else None}
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                    if ev.get("type") in apply:
                        apply[ev["type"]](ev)
                        self.loaded += 1
                except (ValueError, KeyError, TypeError):
                    self.skipped += 1

    def _snapshot(self) -> dict:
        sessions = sorted(self.sessions.values(), key=lambda s: s["last_seen"], reverse=True)
        logins = {}
        for a in self.alerts:
            if a["kind"] == "honey_login":
                logins.setdefault(a["origin"]["sid"], {"high": 0, "low": 0})[a["severity"]] += a["count"]

        def kit(sid):
            k = self.kits.get(sid)
            if not k:
                return None
            return {"username": k["username"],
                    "files": [{"name": f["name"], "handed": f.get("handed", False),
                               "opened": self.file_opens.get(f["id"], 0),
                               "clicks": self.link_clicks.get(f["id"], 0) if f.get("link") else None}
                              for f in k["files"]],
                    "logins": logins.get(sid, {"high": 0, "low": 0})}

        return {
            "log": str(self.path) if self.path else None,
            "unrecorded_turns": self.unrecorded,
            "unrecorded_logins": self.unrecorded_logins,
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
                "kit": kit(s["sid"]),
            } for s in sessions[:MAX_LIST]],
        }
