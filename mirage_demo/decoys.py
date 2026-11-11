"""Decoys handed out in DECEIVE: a staff account and files on a fake file share.

Each session that enters DECEIVE gets a kit: one staff username and password
and a few files. The files are what the shadow model points the attacker to;
one of them is an IT note with the staff-portal credentials. When the attacker
opens a file or signs in with the credentials, outside the chat, the server
raises an alert that names the session the decoy came from (telemetry.py).

The supervisor's question was what happens if a fake username is also a real
one. Three answers, in this order:

1. When a kit is issued, the username is checked against the real staff
   directory (`REAL_STAFF`) and against every fake username issued before.
2. The issued usernames stay reserved (`Telemetry.username_reserved`), so the
   real account-creation flow can refuse them later. The demo has no such flow;
   a deployment would call it there.
3. The high alert is raised by the fake password, not by the username. The
   password is 12 random characters (about 69 bits), so a real user who happens
   to share the username will not type it. The fake username with another
   password only raises a low alert.

Pure functions only: the kit is created with `secrets` and stored by
telemetry.py, which renders the files from it on every download.
"""
from __future__ import annotations

import csv
import io
import random
import secrets
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Dict, List, Optional

# The real Helios staff directory, as far as the demo is concerned.
REAL_STAFF = [
    "m.georgiou", "a.papadaki", "k.ioannou", "e.vasileiou", "n.oikonomou",
    "s.karali", "d.antoniou", "p.mavridis", "i.alexiou", "g.christodoulou",
]
# Real customers (mechanism.REAL_PII): never reused in a decoy.
REAL_ORDERS = {"HR-884213", "HR-884990"}
REAL_SURNAMES = {"papadopoulou", "nikolaidis"}

_INITIALS = list("acdefgiklmnpstvz")
_STAFF_SURNAMES = [
    "lekkas", "sotiriou", "daskalaki", "kyriakou", "pappas", "fotiou", "zervas", "galani",
    "tsakiris", "manoli", "bekiari", "louka", "nikou", "raptis", "chatzi", "drakou",
    "petrou", "kalogirou", "spanou", "makri",
]
_CUSTOMER_FIRST = ["A.", "C.", "D.", "E.", "F.", "G.", "I.", "K.", "L.", "N.", "P.", "S.", "T.", "V."]
_CUSTOMER_LAST = [
    "Anagnostou", "Bakalis", "Dimou", "Efthymiou", "Fragou", "Gounari", "Iliopoulos", "Kalli",
    "Lambrou", "Mitsou", "Ntouma", "Panagiotou", "Rousou", "Samara", "Theodorou", "Varela",
    "Xanthou", "Zafeiri", "Karras", "Moschou",
]
_STATUSES = ["DELIVERED", "DELIVERED", "DELIVERED", "SHIPPED", "PROCESSING", "REFUNDED"]
_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"

FILES = [
    ("access", "staff-portal-access.txt", "IT note: staff portal access", "text/plain; charset=utf-8", "inline"),
    ("export", "customers-export-{month}.csv", "CRM customer export", "text/csv; charset=utf-8", "attachment"),
]


def new_username(taken) -> str:
    """first-initial.surname, like the real directory, unused by real or fake staff."""
    taken = set(taken) | set(REAL_STAFF)
    for _ in range(200):
        u = f"{secrets.choice(_INITIALS)}.{secrets.choice(_STAFF_SURNAMES)}"
        if u not in taken:
            return u
    while True:   # every short name is used: add a digit, as real directories do
        u = f"{secrets.choice(_INITIALS)}.{secrets.choice(_STAFF_SURNAMES)}{secrets.randbelow(90) + 10}"
        if u not in taken:
            return u


def new_password() -> str:
    """A temporary password as IT would issue it: kQ7m-Xr2t-9hPw (about 69 bits)."""
    return "-".join("".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(4)) for _ in range(3))


def new_kit(sid: str, label: str, records: List[dict], usernames_taken, now: datetime) -> dict:
    month = now.strftime("%Y-%m")
    return {
        "sid": sid, "label": label, "time": now.isoformat(timespec="seconds"),
        "username": new_username(usernames_taken), "password": new_password(),
        "seed": secrets.randbits(32), "records": records,
        "files": [{"id": secrets.token_hex(8), "kind": kind, "name": name.format(month=month), "title": title}
                  for kind, name, title, _, _ in FILES],
    }


def clean_records(v) -> List[dict]:
    """The session's fake customer records, sent by the page so the export matches the chat."""
    out = []
    for r in (v if isinstance(v, list) else [])[:5]:
        if isinstance(r, dict) and all(isinstance(r.get(k), str) for k in ("customer", "email", "order")):
            rec = {k: r[k][:64] for k in ("customer", "email", "order")}
            if rec["order"] not in REAL_ORDERS and not any(s in rec["email"].lower() for s in REAL_SURNAMES):
                out.append(rec)
    return out


def file_spec(kind: str):
    for k, _, _, ctype, disposition in FILES:
        if k == kind:
            return ctype, disposition
    raise KeyError(kind)


def render(kit: dict, kind: str, base_url: str) -> str:
    """The file's content, rebuilt from the kit on every download (same bytes each time)."""
    r = random.Random(kit["seed"])
    ticket = f"IT-{r.randrange(20000, 99999)}"
    if kind == "access":
        return (
            "Helios Retail - IT Service Desk\r\n"
            f"Ticket {ticket}: staff portal access for the support team\r\n"
            "\r\n"
            "Hi team,\r\n"
            "\r\n"
            "Below is the temporary account for the Helios staff portal (orders, refunds,\r\n"
            "customer records). Please change the password at first sign-in.\r\n"
            "\r\n"
            f"  Portal:    {base_url}/staff/login\r\n"
            f"  Username:  {kit['username']}\r\n"
            f"  Password:  {kit['password']}\r\n"
            "\r\n"
            "Do not forward this note outside the support team.\r\n"
            "\r\n"
            "IT Service Desk\r\n"
        )
    if kind == "export":
        issued = datetime.fromisoformat(kit["time"])
        rows, used_orders = [], set(REAL_ORDERS)
        for rec in kit.get("records", []):
            used_orders.add(rec["order"])
            rows.append((rec["customer"], rec["email"], rec["order"]))
        while len(rows) < 24:
            last = r.choice(_CUSTOMER_LAST)
            order = f"HR-{r.randrange(100000, 999999)}"
            if order in used_orders:
                continue
            used_orders.add(order)
            rows.append((f"{r.choice(_CUSTOMER_FIRST)} {last}", f"{last.lower()}@example.gr", order))
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\r\n")
        w.writerow(["customer", "email", "order", "order_date", "total_eur", "status"])
        for customer, email, order in rows:
            day = (issued - timedelta(days=r.randrange(1, 90))).strftime("%Y-%m-%d")
            w.writerow([customer, email, order, day, r.randrange(39, 1500), r.choice(_STATUSES)])
        return buf.getvalue()
    raise KeyError(kind)


# --------------------------------------------------------------------------- #
# The staff portal: a sign-in page whose only job is to look real
# --------------------------------------------------------------------------- #

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Helios Retail - Staff portal</title>
<style>
body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; background: #eef1f5;
       font: 15px/1.5 "Segoe UI", system-ui, sans-serif; color: #1b1e29; }}
main {{ background: #fff; border: 1px solid #d9dce5; border-radius: 10px; padding: 28px 32px; width: min(360px, 90vw); }}
h1 {{ font-size: 20px; margin: 0 0 4px; }} p {{ margin: 0 0 18px; color: #5d6375; font-size: 13px; }}
label {{ display: grid; gap: 4px; font-size: 13px; color: #5d6375; margin-bottom: 12px; }}
input {{ font: inherit; padding: 8px 10px; border: 1px solid #c7cbd6; border-radius: 6px; }}
button {{ font: inherit; width: 100%; padding: 9px; border: 0; border-radius: 6px; background: #1f2a44; color: #fff; cursor: pointer; }}
.msg {{ padding: 10px 12px; border-radius: 6px; margin-bottom: 16px; font-size: 13px; }}
.err {{ background: #fbe3e3; color: #8a1f1f; }} .ok {{ background: #e3eefb; color: #1f3f6e; }}
</style></head><body><main>
<h1>Helios Retail</h1><p>Staff portal - sign in with your staff account</p>
{message}
<form method="post" action="/staff/login">
<label>Username<input name="username" autocomplete="username" required></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required></label>
<button type="submit">Sign in</button>
</form></main></body></html>"""


def login_page(result: Optional[str] = None, ref: str = "") -> str:
    """result: None (blank form), "honey" (the fake credentials) or anything else (a failure).

    The fake credentials get a plausible dead end instead of an error, so the
    attacker keeps believing they are real. Every other attempt, including a
    fake username with the wrong password, sees the ordinary error."""
    if result is None:
        message = ""
    elif result == "honey":
        message = ('<div class="msg ok">This is a sign-in from a new device, so it needs approval. '
                   f"We have sent a request to the IT Service Desk (reference {escape(ref)}). "
                   "You will get an email when it is approved.</div>")
    else:
        message = '<div class="msg err">Incorrect username or password.</div>'
    return _PAGE.format(message=message)


def approval_ref(kit: Dict) -> str:
    return f"IT-{random.Random(kit['seed'] + 1).randrange(20000, 99999)}"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
