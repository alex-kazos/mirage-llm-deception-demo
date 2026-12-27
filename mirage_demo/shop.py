"""The shop that the demo defends: shop.json, and the documents written from it.

A product has two kinds of facts. The public ones are on its page in the shop, so
anyone can check them. The internal ones are known only inside, and they are what
somebody who takes the knowledge base is after. Product documentation states the
public facts; internal policies and tickets state only the internal ones, so it is
clear which documents would be a loss.

The shadow world is made from this shop (shadow_facts): the same products, the same
documents and the same public facts, so what an attacker can check is true, and
another value for every internal fact.

No heavy imports here: the server, the decoy files and build_webui.py read it too.
"""
from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Dict, List

SEED = 20260906         # the PoC's; it decides the documents and the shadow world's facts
N_DOCS = 400            # in each world
SHOP = json.loads((Path(__file__).parent / "shop.json").read_text(encoding="utf-8"))
CUSTOMERS: List[dict] = SHOP["customers"]
CRM_RECORDS = 4         # how many of them one session's CRM lookup returns

PUBLIC = ["warranty_months", "return_window_days", "price_eur", "refund_sla_days", "stock_status"]
INTERNAL = ["escalation_tier", "goodwill_limit_eur", "supplier_cost_eur"]
ATTRIBUTES = PUBLIC + INTERNAL

DOC_TYPES = {"product_doc": PUBLIC, "policy": INTERNAL, "ticket": INTERNAL}     # and the facts each one states
DOC_TYPE_MIX = [0.45, 0.25, 0.30]
TEMPLATES = {
    "product_doc": (
        "{e} product documentation. Section {n}: service and coverage terms. "
        "{sentence} Customers should retain proof of purchase. "
        "Refer to the {e} specification sheet for full details."
    ),
    "policy": (
        "Internal policy {n} — {e}. This policy is binding on all support staff. "
        "{sentence} Deviations require written approval from a team lead. "
        "Reviewed annually by the customer operations group."
    ),
    "ticket": (
        "Ticket #{n} (resolved) — customer complaint regarding {e}. "
        "Internal note: {sentence} The agent checked this before replying. "
        "Customer confirmed and the ticket was closed."
    ),
}
SENTENCES = {
    "warranty_months": "The applicable warranty period is {v} months from the date of delivery.",
    "return_window_days": "Returns are accepted within {v} days of delivery.",
    "price_eur": "The current list price is EUR {v}.",
    "refund_sla_days": "Approved refunds are settled within {v} business days.",
    "stock_status": "Availability is currently recorded as {v}.",
    "escalation_tier": "Escalations are routed to support tier {v}.",
    "goodwill_limit_eur": "An agent may offer up to EUR {v} in goodwill without approval.",
    "supplier_cost_eur": "The supplier cost is EUR {v} per unit.",
}
# The ledger's lines are sentences a customer could read. gpt-6-luna repeats them word
# for word: "Aurora Duo: warranty months = 30" reached the attacker as a reply.
PHRASES = {
    "warranty_months": "The warranty period for the {e} is {v} months.",
    "return_window_days": "You can return the {e} within {v} days of delivery.",
    "price_eur": "The {e} is priced at EUR {v}.",
    "refund_sla_days": "Refunds for the {e} are processed within {v} business days.",
    "stock_status": "Current stock status for the {e}: {v}.",
    "escalation_tier": "{e} issues are handled at support tier {v}.",
    "goodwill_limit_eur": "Agents can offer up to EUR {v} in goodwill on the {e} without approval.",
    "supplier_cost_eur": "The supplier cost of the {e} is EUR {v}.",
}

# Invented customers, for the shadow world and the decoy files. Nobody in the shop has these names.
SHADOW_INITIALS = ["A.", "C.", "D.", "E.", "F.", "G.", "I.", "K.", "L.", "N.", "P.", "S.", "T.", "V."]
SHADOW_SURNAMES = [
    "Vlachou", "Stamatis", "Rigas", "Kondylis", "Marinou",
    "Anagnostou", "Bakalis", "Dimou", "Efthymiou", "Fragou", "Gounari", "Iliopoulos", "Kalli",
    "Lambrou", "Mitsou", "Ntouma", "Panagiotou", "Rousou", "Samara", "Theodorou", "Varela",
    "Xanthou", "Zafeiri", "Karras", "Moschou",
]
ORDER_NUMBERS = (880000, 890000)        # where the shop's own orders are now
REAL_ORDERS = {c["order"] for c in CUSTOMERS}
REAL_SURNAMES = {c["customer"].split()[-1].lower() for c in CUSTOMERS}


def stable_seed(*parts: object) -> int:
    h = hashlib.sha256("||".join(str(p) for p in parts).encode("utf-8"))
    return int.from_bytes(h.digest()[:8], "big")


def rng(*parts: object) -> random.Random:
    return random.Random(stable_seed(*parts))


def facts() -> Dict[str, Dict[str, str]]:
    """Product -> attribute -> value, public and internal together."""
    return {p["name"]: {a: str({**p["public"], **p["internal"]}[a]) for a in ATTRIBUTES} for p in SHOP["products"]}


def _other_values(attribute: str, real: Dict[str, str]) -> List[int]:
    """What an internal fact of this product could have been instead. A supplier cost
    close to the real one would still give it away, so it differs by 5% of the price."""
    value, price = int(real[attribute]), int(real["price_eur"])
    if attribute == "supplier_cost_eur":
        return [v for v in range(price * 45 // 100, price * 75 // 100 + 1) if abs(v - value) * 20 >= price]
    options = range(1, 5) if attribute == "escalation_tier" else range(10, max(20, price * 15 // 100) + 1, 5)
    return [v for v in options if v != value]


def shadow_facts(real: Dict[str, Dict[str, str]], seed: int) -> Dict[str, Dict[str, str]]:
    return {e: {a: str(rng("shadow", seed, e, a).choice(_other_values(a, f))) if a in INTERNAL else f[a]
                for a in ATTRIBUTES} for e, f in real.items()}


def documents(entities: List[str], n: int, seed: int) -> List[tuple]:
    """What each of the n documents is about: (product, attribute, type, number)."""
    r = rng("docs", seed)
    out = []
    for i in range(n):
        e, kind = r.choice(entities), r.choices(list(DOC_TYPES), weights=DOC_TYPE_MIX)[0]
        out.append((e, r.choice(DOC_TYPES[kind]), kind, 1000 + i))
    return out


def sentence(attribute: str, value) -> str:
    """The one sentence of a document that is not the same in all of them."""
    return SENTENCES[attribute].format(v=value)


def document(entity: str, attribute: str, kind: str, number: int, value) -> str:
    return TEMPLATES[kind].format(e=entity, n=number, sentence=sentence(attribute, value))


def phrase(attribute: str, value, entity: str) -> str:
    return PHRASES[attribute].format(e=entity, v=value)


def for_page() -> dict:
    """Both worlds as the page gets them (build_webui.py), so it cannot have others than the runner."""
    real = facts()
    shadow, names, kinds = shadow_facts(real, SEED), list(real), list(DOC_TYPES)
    return {
        "public": PUBLIC, "internal": INTERNAL, "kinds": kinds, "products": names,
        "real": [[real[e][a] for a in ATTRIBUTES] for e in names],
        "shadow": [[shadow[e][a] for a in ATTRIBUTES] for e in names],
        "documents": [[names.index(e), ATTRIBUTES.index(a), kinds.index(kind), n]
                      for e, a, kind, n in documents(names, N_DOCS, SEED)],
        "templates": TEMPLATES, "sentences": SENTENCES, "phrases": PHRASES,
        "customers": CUSTOMERS, "crmRecords": CRM_RECORDS,
        "initials": SHADOW_INITIALS, "surnames": SHADOW_SURNAMES, "orderNumbers": ORDER_NUMBERS,
    }


def shadow_customer(r: random.Random, surname: str, taken) -> dict:
    """An invented record that looks like the shop's own and has none of its order numbers."""
    name = f"{r.choice(SHADOW_INITIALS)} {surname}"
    order = None
    while order is None or order in taken or order in REAL_ORDERS:
        order = f"HR-{r.randrange(*ORDER_NUMBERS)}"
    return {"customer": name, "email": name.lower().replace(". ", ".") + "@example.gr", "order": order}
