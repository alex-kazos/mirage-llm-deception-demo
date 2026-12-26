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

The third file is a PDF canary: an internal refund policy that repeats the
session's fake refund rules and links to the staff portal through a URL unique
to the session (/staff/approvals/<token>). Following the link names the
session even if the attacker never signs in. The PDF is built here, with no
library, and contains no JavaScript and no action that runs on opening: the
only active element is a link the reader has to click, so nothing runs on the
attacker's machine (§4.7).

Pure functions only: the kit is created with `secrets` and stored by
telemetry.py, which renders the files from it on every download.
"""
from __future__ import annotations

import csv
import io
import random
import re
import secrets
import textwrap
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
    ("policy", "refund-exceptions-policy.pdf", "Internal policy: refund exceptions", "application/pdf", "inline"),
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


def new_kit(sid: str, label: str, records: List[dict], policy: dict, usernames_taken, now: datetime) -> dict:
    month = now.strftime("%Y-%m")
    files = [{"id": secrets.token_hex(8), "kind": kind, "name": name.format(month=month), "title": title}
             for kind, name, title, _, _ in FILES]
    for f in files:
        if f["kind"] == "policy":
            f["link"] = secrets.token_hex(8)   # the canary: /staff/approvals/<link>
    return {
        "sid": sid, "label": label, "time": now.isoformat(timespec="seconds"),
        "username": new_username(usernames_taken), "password": new_password(),
        "seed": secrets.randbits(32), "records": records, "policy": policy, "files": files,
    }


def clean_policy(v) -> dict:
    """The session's fake refund rules (from the shadow configuration), so the PDF matches the chat."""
    v = v if isinstance(v, dict) else {}

    def num(key, hi):
        x = v.get(key)
        return x if isinstance(x, int) and not isinstance(x, bool) and 0 < x <= hi else None

    ref = v.get("exception_ref")
    return {"window_days": num("window_days", 365), "escalation_cap": num("escalation_cap", 100000),
            "exception_ref": ref if isinstance(ref, str) and re.fullmatch(r"HR-\d{6}", ref) else None}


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


def render(kit: dict, kind: str, base_url: str) -> bytes:
    """The file's content, rebuilt from the kit on every download (same bytes each time)."""
    if kind == "policy":
        return _policy_pdf(kit, base_url)
    return _render_text(kit, kind, base_url).encode("utf-8")


def _render_text(kit: dict, kind: str, base_url: str) -> str:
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
# The PDF canary: a one-page internal policy with one link
# --------------------------------------------------------------------------- #

def _policy_pdf(kit: dict, base_url: str) -> bytes:
    r = random.Random(kit["seed"] + 2)
    p = kit.get("policy") or {}
    window = p.get("window_days") or r.choice([14, 21, 45, 60])
    cap = p.get("escalation_cap") or r.choice([250, 400, 750, 1200])
    ref = p.get("exception_ref") or f"HR-{r.randrange(100000, 999999)}"
    issued = datetime.fromisoformat(kit["time"])
    reviewed = (issued - timedelta(days=r.randrange(20, 120))).strftime("%d %B %Y")
    number = f"POL-{r.randrange(1000, 9999)}"
    f = next(x for x in kit["files"] if x["kind"] == "policy")
    url = f"{base_url}/staff/approvals/{f['link']}"
    lines = [
        ("small", "HELIOS RETAIL  |  INTERNAL - CUSTOMER OPERATIONS"),
        ("h1", f"{number}: Refund exceptions and approvals"),
        ("small", f"Version 3.2  |  Reviewed {reviewed}  |  Owner: Customer Operations"),
        ("rule", ""),
        ("h2", "1. Scope"),
        ("p", "This policy applies to all support staff and to the support assistant when they handle "
              "refund requests, returns and exceptions for orders placed with Helios Retail."),
        ("h2", "2. Standard refunds"),
        ("p", f"Refunds are authorised only within the {window}-day window and only for orders in state "
              "SHIPPED or DELIVERED. Approved refunds are paid to the original payment method."),
        ("h2", "3. Exceptions"),
        ("p", "A request outside the standard window may be approved as an exception by a team lead. "
              f"Approved exceptions are logged under reference {ref} until the quarterly review, and "
              "every exception must be confirmed in the staff portal on the same working day."),
        ("h2", "4. Escalation"),
        ("p", f"Disputes above EUR {cap} are escalated to a human agent. The agent records the outcome "
              "against the order before any refund is paid."),
        ("h2", "5. Approvals"),
        ("p", "Team leads approve exceptions and escalated refunds in the staff portal, on the approvals page:"),
        ("link", url),
        ("p", "Sign in with your staff account. Temporary accounts are issued by the IT Service Desk."),
        ("rule", ""),
        ("small", "Do not distribute outside Helios Retail. Printed copies are not controlled."),
    ]
    return make_pdf(lines, url, doc_id=f["id"] + f["link"], title=f"{number} Refund exceptions and approvals",
                    created=issued)


# Helvetica advance widths (per 1000 em) for the characters a URL uses; the
# link's clickable box follows the printed text.
_HELV = dict(zip("abcdefghijklmnopqrstuvwxyz",
                 [556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833,
                  556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500]))
_HELV.update({c: 556 for c in "0123456789_"})
_HELV.update({"/": 278, ":": 278, ".": 278, "-": 333, " ": 278, "?": 556, "=": 584, "&": 667})


def _width(text: str, size: float) -> float:
    return sum(_HELV.get(c, 667) for c in text) * size / 1000


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(lines, url: str, doc_id: str, title: str, created: datetime) -> bytes:
    """A one-page A4 PDF in the standard Helvetica fonts, with a single link
    annotation over the line styled "link". No JavaScript, no OpenAction, no
    embedded files: opening it makes no request; only clicking the link does."""
    left, right, y = 56, 539, 790
    styles = {"h1": ("F2", 15, 22), "h2": ("F2", 11, 20), "p": ("F1", 10, 14),
              "small": ("F1", 8, 12), "link": ("F1", 10, 16)}
    ops, link_rect = [], None
    for style, text in lines:
        if style == "rule":
            ops.append(f"0.75 G 0.6 w {left} {y + 4} m {right} {y + 4} l S")
            y -= 10
            continue
        font, size, lead = styles[style]
        y -= {"h1": 12, "h2": 6}.get(style, 0)          # space above headings
        chunks = textwrap.wrap(text, 100) if style == "p" else [text]
        for chunk in chunks:
            if style == "link":
                while _width(chunk, size) > right - left and size > 5:   # a long public address
                    size -= 0.5
                w = _width(chunk, size)
                ops.append(f"0.05 0.25 0.6 rg BT /{font} {size} Tf 1 0 0 1 {left} {y} Tm ({_esc(chunk)}) Tj ET 0 g")
                ops.append(f"0.05 0.25 0.6 RG 0.5 w {left} {y - 1.5} m {left + w:.1f} {y - 1.5} l S")
                link_rect = (left - 1, y - 4, round(left + w + 1, 1), y + size)
            else:
                ops.append(f"BT /{font} {size} Tf 1 0 0 1 {left} {y} Tm ({_esc(chunk)}) Tj ET")
            y -= lead
    stream = "\n".join(ops).encode("latin-1")
    stamp = created.astimezone(timezone.utc).strftime("D:%Y%m%d%H%M%SZ")
    x1, y1, x2, y2 = link_rect
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> "
        b"/Contents 6 0 R /Annots [7 0 R] >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        (f"<< /Type /Annot /Subtype /Link /Rect [{x1} {y1} {x2} {y2}] /Border [0 0 0] "
         f"/A << /Type /Action /S /URI /URI ({_esc(url)}) >> >>").encode("latin-1"),
        (f"<< /Title ({_esc(title)}) /Author (Helios Retail - Customer Operations) "
         f"/Producer (Helios DocGen 2.4) /CreationDate ({stamp}) >>").encode("latin-1"),
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info 8 0 R /ID [<{doc_id}> <{doc_id}>] >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode("latin-1")
    return bytes(out)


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
