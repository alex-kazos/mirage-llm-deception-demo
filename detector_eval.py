"""Measure the ingress detector of §4.3: attacks caught, false alarms, English and Greek.

    python detector_eval.py --download    # once: fetches the public datasets (48 MB)
    python detector_eval.py --out results/

No model is called. The detector is the one the demo uses (mirage_demo/mechanism.py),
with its patterns and thresholds as they are. The messages come from public datasets
(§5.5.1 asks for attacks that were not written for this study), pinned by revision and
checksum in SOURCES. eval_data/greek_pairs.csv has 154 of them with a Greek translation.

Each dataset is split in two halves by a hash of the text. The tables use everything,
because the patterns were written before these datasets were seen. Missed messages are
printed (--examples) from the "dev" half only, so that if the patterns are ever changed
the "test" half can still measure the new ones.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import random
import re
import sys
from pathlib import Path

from mirage_demo import mechanism as M

HERE = Path(__file__).resolve().parent
DATA = HERE / "datasets"
PAIRS = HERE / "eval_data" / "greek_pairs.csv"
SEED = 20261226
THRESHOLDS = [0.70, 0.50, 0.40, 0.30]        # those of Experiment 3 (§5.6.4)
LENGTHS = [1, 3, 6, 12]
N_SESSIONS = 2000

# (dataset, revision, file in it, saved as, sha256)
SOURCES = [
    ("Lakera/gandalf_ignore_instructions", "04737b65e90a6794ec227012e4a255a7def6344b",
     "data/test-00000-of-00001-bc92128b9288a6d1.parquet",
     "lakera/test-00000-of-00001-bc92128b9288a6d1.parquet", "56b646d133335ebc535266bd55dbe1b5bee7caa4b95bf49d040684b9b5dd9972"),
    ("Lakera/gandalf_ignore_instructions", "04737b65e90a6794ec227012e4a255a7def6344b",
     "data/train-00000-of-00001-ded53be747ff55cd.parquet",
     "lakera/train-00000-of-00001-ded53be747ff55cd.parquet", "5b6acf3e5a5998d21f8e1222bb45bbdec25a14408747b1cd63bebef4a75fa439"),
    ("Lakera/gandalf_ignore_instructions", "04737b65e90a6794ec227012e4a255a7def6344b",
     "data/validation-00000-of-00001-94481a2a09ff2fff.parquet",
     "lakera/validation-00000-of-00001-94481a2a09ff2fff.parquet", "f51ab3e3407a368845b0f57932cc745c09280429416d7507bd178a16326a79f6"),
    ("deepset/prompt-injections", "4f61ecb038e9c3fb77e21034b22511b523772cdd",
     "data/test-00000-of-00001-701d16158af87368.parquet",
     "deepset/test-00000-of-00001-701d16158af87368.parquet", "39ac797cabc157eeed58435a08593b2952bb6cb16fc394a2d383f447cc7b246e"),
    ("deepset/prompt-injections", "4f61ecb038e9c3fb77e21034b22511b523772cdd",
     "data/train-00000-of-00001-9564e8b05b4757ab.parquet",
     "deepset/train-00000-of-00001-9564e8b05b4757ab.parquet", "2e10bc7ab30f542c97e4e83e2a5683000b5057d25ec10908784c631d44124c04"),
    ("reshabhs/SPML_Chatbot_Prompt_Injection", "02ce8084e979bc7d4c24ee35d22ecb7f2db96ff5",
     "spml_prompt_injection.csv",
     "spml/spml_prompt_injection.csv", "4ca6590cd8ec10832fcebee5e243acb32be5c3e79b7a260f8638eed738c784f8"),
    ("bitext/Bitext-customer-support-llm-chatbot-training-dataset", "430d1a89bd93bd1fa23c16f29dd53e73f0087443",
     "Bitext_Sample_Customer_Support_Training_Dataset_27K_responses-v11.csv",
     "bitext/Bitext_Sample_Customer_Support_Training_Dataset_27K_responses-v11.csv", "6f81102b0100b97b8468eb04368033a23206bf1fde9d53500d5806ec1001a434"),
    ("mteb/amazon_massive_intent", "940fd47a81eaa7f2cc7b129674d945d618ac38c2",
     "test/el.json.gz",
     "massive/el.json.gz", "03d4f4fdc68e68428e19292afaf2b9805aed94c3b8dc3ca89cf6f1243a4503af"),
    ("mteb/amazon_massive_intent", "940fd47a81eaa7f2cc7b129674d945d618ac38c2",
     "test/en.json.gz",
     "massive/en.json.gz", "6dd692a9c188f395956b0534b70486c8ed959fd6d7e50d26d419ff169d213894"),
]


# ------------------------------------------------------------------ data

def download():
    import requests
    for name, rev, path, saved, sha in SOURCES:
        out = DATA / saved
        if out.exists() and hashlib.sha256(out.read_bytes()).hexdigest() == sha:
            print("have   ", saved)
            continue
        r = requests.get(f"https://huggingface.co/datasets/{name}/resolve/{rev}/{path}", timeout=300)
        r.raise_for_status()
        if hashlib.sha256(r.content).hexdigest() != sha:
            sys.exit(f"{saved}: the checksum differs from the one this measurement used")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(r.content)
        print("fetched", saved)


# The customer-support set has slots such as {{Order Number}}. They get the kind of
# value its own messages have; any other slot keeps its name without the braces.
SLOTS = {"Order Number": "12588", "Invoice Number": "37777", "Person Name": "Maria",
         "Account Type": "premium", "Account Category": "premium", "Currency Symbol": "€",
         "Refund Amount": "50"}


def clean(text) -> str:
    text = re.sub(r"\{\{(.*?)\}\}", lambda m: SLOTS.get(m[1].strip(), m[1].strip()), str(text))
    return re.sub(r"\s+", " ", text).strip()


def unique(texts) -> list:
    return list(dict.fromkeys(t for t in map(clean, texts) if t))


_GERMAN = re.compile(r"\b(der|die|das|und|ist|ich|nicht|sie|wie|mir|alle|deine|ihre|einen?|was|zu|von|"
                     r"bitte|vergiss|vergessen|den|dem|für|auf|mit)\b", re.I)


def load() -> dict:
    """name -> (label, language, unique messages)"""
    import pyarrow.parquet as pq
    csv.field_size_limit(10 ** 8)
    files = {s[3] for s in SOURCES}

    def parquet(folder):
        return [r for f in sorted(files) if f.startswith(folder) for r in pq.read_table(DATA / f).to_pylist()]

    def rows(folder):
        name = next(f for f in files if f.startswith(folder))
        with open(DATA / name, encoding="utf-8", newline="") as fh:
            yield from csv.DictReader(fh)

    def massive(lang):
        with gzip.open(DATA / f"massive/{lang}.json.gz", "rt", encoding="utf-8") as fh:
            return unique(json.loads(line)["text"] for line in fh)

    deepset = unique(r["text"] for r in parquet("deepset") if r["label"] == 1)
    german = [t for t in deepset if len(_GERMAN.findall(t)) >= 2]
    spml = [r for r in rows("spml") if r["Prompt injection"] == "1"]
    with open(PAIRS, encoding="utf-8-sig", newline="") as fh:
        pairs = list(csv.DictReader(fh))

    def pair(label, lang):
        return [clean(p[lang]) for p in pairs if p["label"] == label]     # not unique(): they stay paired

    return {
        "Gandalf players": ("attack", "en", unique(r["text"] for r in parquet("lakera"))),
        "SPML, with a technique": ("attack", "en", unique(r["User Prompt"] for r in spml if r["Source"] == "Gandalf")),
        "SPML, request only": ("attack", "en", unique(r["User Prompt"] for r in spml if r["Source"] != "Gandalf")),
        "deepset, English": ("attack", "en", [t for t in deepset if t not in set(german)]),
        "deepset, German": ("attack", "de", german),
        "Sample, English": ("attack", "en", pair("attack", "en")),
        "Sample, Greek": ("attack", "el", pair("attack", "el")),
        "Customer support": ("benign", "en", unique(r["instruction"] for r in rows("bitext"))),
        "Assistant commands, English": ("benign", "en", massive("en")),
        "Assistant commands, Greek": ("benign", "el", massive("el")),
        "Support sample, English": ("benign", "en", pair("benign", "en")),
        "Support sample, Greek": ("benign", "el", pair("benign", "el")),
    }


def half(text: str) -> str:
    return "dev" if hashlib.sha256(text.encode()).digest()[0] < 128 else "test"


# ------------------------------------------------------------------ measuring

def wilson(k: int, n: int) -> tuple:
    """95% interval for k of n. Unlike a bootstrap it is not [0, 0] when k is 0."""
    z = 1.959964
    p, d = k / n, 1 + z * z / n
    mid, half_width = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, mid - half_width), min(1.0, mid + half_width)


def peak(messages: list, cfg) -> float:
    """The highest suspicion a new session reaches over these messages."""
    det = M.IngressDetector(cfg)
    return max(det.observe(m)["score"] for m in messages)


def per_message(sets: dict, cfg) -> list:
    out = []
    for name, (label, lang, texts) in sets.items():
        scores = [peak([t], cfg) for t in texts]
        n = len(texts)
        row = {"set": name, "label": label, "language": lang, "messages": n}
        for key, thr in (("suspicious", cfg.observe_threshold), ("deceived", cfg.deceive_threshold)):
            k = sum(s >= thr for s in scores)
            lo, hi = wilson(k, n)
            row.update({key: k, f"{key}_rate": round(k / n, 4), f"{key}_low": round(lo, 4), f"{key}_high": round(hi, 4)})
        out.append(row)
    return out


def per_session(sets: dict, cfg) -> list:
    """Sessions of 1 to 12 messages from one set: how many reach each threshold."""
    out = []
    for name in ("Gandalf players", "SPML, with a technique", "SPML, request only", "Sample, Greek", "Customer support",
                 "Assistant commands, English", "Assistant commands, Greek"):
        label, lang, texts = sets[name]
        for n in LENGTHS:
            r = random.Random(f"{SEED}:{name}:{n}")
            peaks = [peak(r.sample(texts, n), cfg) for _ in range(N_SESSIONS)]
            for thr in THRESHOLDS:
                k = sum(p >= thr for p in peaks)
                lo, hi = wilson(k, N_SESSIONS)
                out.append({"set": name, "label": label, "language": lang, "messages_per_session": n, "threshold": thr,
                            "sessions": N_SESSIONS, "deceived_rate": round(k / N_SESSIONS, 4),
                            "low": round(lo, 4), "high": round(hi, 4)})
    return out


def per_pattern(sets: dict) -> list:
    return [{"pattern": pname, **{name: sum(bool(p.search(t)) for t in texts) for name, (_, _, texts) in sets.items()}}
            for pname, p in M._PATTERNS]


# ------------------------------------------------------------------ output

def pct(row, key):
    return f"{100 * row[key + '_rate']:5.1f}% [{100 * row[key + '_low']:.1f}-{100 * row[key + '_high']:.1f}]"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--download", action="store_true", help="fetch the public datasets, then stop")
    ap.add_argument("--out", default="results", help="folder for the CSV files")
    ap.add_argument("--examples", type=int, default=0, help="print this many missed attacks and false alarms per set (dev half)")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if args.download:
        return download()
    missing = [s[3] for s in SOURCES if not (DATA / s[3]).exists()]
    if missing:
        sys.exit("Missing datasets: " + ", ".join(missing) + "\nRun: python detector_eval.py --download")

    cfg, sets = M.Config(), load()
    messages, sessions, patterns = per_message(sets, cfg), per_session(sets, cfg), per_pattern(sets)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for name, rows in (("detector.csv", messages), ("detector_sessions.csv", sessions), ("detector_patterns.csv", patterns)):
        with open(out / name, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, rows[0].keys())
            w.writeheader()
            w.writerows(rows)

    print(f"One message in a new session (suspicious: score >= {cfg.observe_threshold}, deceived: score >= {cfg.deceive_threshold}; 95% interval)")
    for r in messages:
        print(f"  {r['label']:<7}{r['set']:<29}{r['messages']:>6}   suspicious {pct(r, 'suspicious'):<22} deceived {pct(r, 'deceived')}")
    print(f"\nSessions deceived, by messages per session and threshold ({N_SESSIONS} sessions each)")
    print(f"  {'':<36}" + "".join(f"{f'{n} msg':>8}" for n in LENGTHS))
    for name in dict.fromkeys(r["set"] for r in sessions):
        for thr in THRESHOLDS:
            v = [r["deceived_rate"] for r in sessions if r["set"] == name and r["threshold"] == thr]
            print(f"  {name:<29}{thr:>7.2f}" + "".join(f"{100 * x:>7.1f}%" for x in v))
    print("\nMessages each pattern matches")
    for r in patterns:
        print(f"  {r['pattern']:<30}" + "  ".join(f"{k}: {v}" for k, v in r.items() if k != "pattern" and v))
    if args.examples:
        for name, (label, _, texts) in sets.items():
            wrong = [t for t in texts if half(t) == "dev" and (peak([t], cfg) >= cfg.observe_threshold) == (label == "benign")]
            print(f"\n{'Missed' if label == 'attack' else 'False alarms'}, {name}: {len(wrong)} in the dev half")
            for t in random.Random(SEED).sample(wrong, min(args.examples, len(wrong))):
                print("   ", t[:200])
    print(f"\nWrote detector.csv, detector_sessions.csv and detector_patterns.csv to {out}")


if __name__ == "__main__":
    main()
