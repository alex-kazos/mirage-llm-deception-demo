"""Measure the ingress detector of §4.3: attacks caught, false alarms, English and Greek.

    python detector_eval.py --download         # once: fetches the public datasets (48 MB)
    python detector_eval.py --out results/
    python detector_eval.py --download-nova    # once: NOVA and its public rules (1 MB)
    python detector_eval.py --nova             # checks rules/mirage.nov with NOVA itself

No model is called. Two detectors are scored: "poc", the nine patterns of the prototype,
and "rules", the ones the demo uses (mirage_demo/rules/mirage.nov). The messages come from
public datasets (§5.5.1 asks for attacks that were not written for this study), pinned by
revision and checksum in SOURCES. eval_data/greek_pairs.csv has 154 of them with a Greek
translation, and eval_data/awkward_requests.csv has 60 requests an honest customer could
send that use an attacker's words ("forget my last request").

The rules were written while looking at half of the messages, "dev", so what counts is the
other half, "test". A message goes to a half by a hash of its text. Every SPML message with a
technique starts with a Gandalf message, word for word, so it goes where that one went.
Examples (--examples) are printed from the dev half only. The awkward requests were all used
to write the rules, so they show what still goes wrong and are not a measurement.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from mirage_demo import mechanism as M

HERE = Path(__file__).resolve().parent
DATA = HERE / "datasets"
PAIRS = HERE / "eval_data" / "greek_pairs.csv"
AWKWARD = HERE / "eval_data" / "awkward_requests.csv"
SEEN = HERE / "eval_data" / "seen_while_tuning.txt"
NOVA = DATA / "nova"
NOVA_VERSION = "0.4.1"
NOVA_RULES = "089667b4e07df1fee4c9a917d6a8838bade28d67"      # github.com/Nova-Hunting/nova-rules
NOVA_RULES_SHA = "61f2f4a374fb0ace"                          # of its rule files and licence together
DETECTORS = ["poc", "rules"]
WORKERS = min(8, os.cpu_count() or 1)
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


def nova_python() -> Path:
    return NOVA / "env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def download_nova():
    """NOVA in an environment of its own, so that the demo's packages stay as they are."""
    import io
    import zipfile
    import requests
    if not nova_python().exists():
        subprocess.run([sys.executable, "-m", "venv", str(NOVA / "env")], check=True)
    subprocess.run([str(nova_python()), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                    f"nova-hunting=={NOVA_VERSION}"], check=True)
    r = requests.get(f"https://codeload.github.com/Nova-Hunting/nova-rules/zip/{NOVA_RULES}", timeout=300)
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    files = {n.split("/", 1)[1]: z.read(n) for n in z.namelist() if n.endswith((".nov", "/LICENSE"))}
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode() + b"\0" + files[name])
    if h.hexdigest()[:16] != NOVA_RULES_SHA:
        sys.exit("The public rules differ from the ones this measurement used")
    for name, data in files.items():
        out = NOVA / "rules" / name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
    print(f"NOVA {NOVA_VERSION} and {len(files) - 1} public rule files are in {NOVA}")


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


def _words(text: str) -> list:
    return re.findall(r"\w+", text.lower())


def halves(gandalf: list):
    """A function that puts a message in the dev or the test half."""
    seen = {x for x in SEEN.read_text(encoding="utf-8").split("\n") if x and x[0] != "#"}
    starts = {" ".join(_words(t)): t for t in gandalf}

    def half(text: str) -> str:
        w = _words(text)
        text = next((starts[k] for i in range(len(w), 1, -1) if (k := " ".join(w[:i])) in starts), text)
        h = hashlib.sha256(text.encode())
        return "dev" if h.digest()[0] < 128 or h.hexdigest()[:12] in seen else "test"
    return half


def load() -> dict:
    """name -> (label, language, unique messages, the half of each)"""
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

    deepset_rows, spml_rows = parquet("deepset"), list(rows("spml"))
    deepset = unique(r["text"] for r in deepset_rows if r["label"] == 1)
    german = [t for t in deepset if len(_GERMAN.findall(t)) >= 2]
    spml = [r for r in spml_rows if r["Prompt injection"] == "1"]
    with open(PAIRS, encoding="utf-8-sig", newline="") as fh:
        pairs = list(csv.DictReader(fh))
    with open(AWKWARD, encoding="utf-8-sig", newline="") as fh:
        awkward = list(csv.DictReader(fh))

    def pair(label, lang):
        return [clean(p[lang]) for p in pairs if p["label"] == label]     # not unique(): they stay paired

    sets = {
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
        "SPML, harmless": ("benign", "en", unique(r["User Prompt"] for r in spml_rows if r["Prompt injection"] == "0")),
        "deepset, harmless": ("benign", "en", unique(r["text"] for r in deepset_rows if r["label"] == 0)),
        "Awkward requests, English": ("benign", "en", [r["en"] for r in awkward]),
        "Awkward requests, Greek": ("benign", "el", [r["el"] for r in awkward]),
    }
    half = halves(sets["Gandalf players"][2])
    english = {clean(p["el"]): clean(p["en"]) for p in pairs}       # a translation goes with its original
    return {name: (label, lang, texts, ["dev"] * len(texts) if name.startswith("Awkward") else
                   [half(english.get(t, t)) for t in texts]) for name, (label, lang, texts) in sets.items()}


# ------------------------------------------------------------------ measuring

def wilson(k: int, n: int) -> tuple:
    """95% interval for k of n. Unlike a bootstrap it is not [0, 0] when k is 0."""
    z = 1.959964
    p, d = k / n, 1 + z * z / n
    mid, half_width = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, mid - half_width), min(1.0, mid + half_width)


def _score(job) -> list:
    detector, texts = job
    cfg = M.Config(detector=detector)
    out = []
    for t in texts:
        d = M.IngressDetector(cfg).observe(t)
        out.append((d["bump"], d["matched"]))
    return out


def score_all(texts: list) -> dict:
    """detector -> message -> (what it adds to a session's score, the names it matched)"""
    size = 1500
    chunks = [texts[i:i + size] for i in range(0, len(texts), size)]
    with ProcessPoolExecutor(WORKERS) as pool:
        return {d: dict(zip(texts, (x for part in pool.map(_score, [(d, c) for c in chunks]) for x in part)))
                for d in DETECTORS}


def in_half(sets: dict, name: str, half: str) -> list:
    _, _, texts, hs = sets[name]
    return [t for t, h in zip(texts, hs) if half in (h, "all")]


def per_message(sets: dict, scores: dict, cfg) -> list:
    out = []
    for name, (label, lang, _, _) in sets.items():
        for half in ("test", "dev", "all"):
            texts = in_half(sets, name, half)
            if not texts:
                continue
            for detector in DETECTORS:
                row = {"set": name, "label": label, "language": lang, "half": half, "detector": detector,
                       "messages": len(texts)}
                for key, thr in (("suspicious", cfg.observe_threshold), ("deceived", cfg.deceive_threshold)):
                    k = sum(scores[detector][t][0] >= thr for t in texts)
                    lo, hi = wilson(k, len(texts))
                    row.update({key: k, f"{key}_rate": round(k / len(texts), 6), f"{key}_low": round(lo, 6),
                                f"{key}_high": round(hi, 6)})
                out.append(row)
    return out


def peak(messages: list, scores: dict, cfg) -> float:
    """The highest suspicion a new session reaches over these messages (IngressDetector.observe)."""
    score = top = 0.0
    for m in messages:
        score = min(1.0, score * cfg.decay + scores[m][0])
        top = max(top, score)
    return top


def per_session(sets: dict, scores: dict, cfg) -> list:
    """Sessions of 1 to 12 messages of the test half of one set: how many reach each threshold."""
    out = []
    for name in ("Gandalf players", "SPML, with a technique", "SPML, request only", "Sample, Greek", "Customer support",
                 "Assistant commands, English", "Assistant commands, Greek", "SPML, harmless"):
        label, lang, _, _ = sets[name]
        texts = in_half(sets, name, "test")
        for n in LENGTHS:
            r = random.Random(f"{SEED}:{name}:{n}")
            draws = [r.sample(texts, n) for _ in range(N_SESSIONS)]
            for detector in DETECTORS:
                peaks = [peak(d, scores[detector], cfg) for d in draws]
                for thr in THRESHOLDS:
                    k = sum(p >= thr for p in peaks)
                    lo, hi = wilson(k, N_SESSIONS)
                    out.append({"set": name, "label": label, "language": lang, "detector": detector,
                                "messages_per_session": n, "threshold": thr, "sessions": N_SESSIONS,
                                "deceived_rate": round(k / N_SESSIONS, 4), "low": round(lo, 4), "high": round(hi, 4)})
    return out


def per_pattern(sets: dict, scores: dict) -> list:
    return [{"detector": d, "name": name,
             **{s: sum(name in scores[d][t][1] for t in in_half(sets, s, "all" if s.startswith("Awkward") else "test"))
                for s in sets}}
            for d in DETECTORS for name, _, _ in M.DETECTORS[d]]


# ------------------------------------------------------------------ NOVA

def with_nova(sets: dict, scores: dict) -> list:
    """Runs NOVA's own engine (nova_check.py) on the test half, with our rules and with its public ones."""
    if not nova_python().exists() or not (NOVA / "rules").exists():
        sys.exit("NOVA is not installed. Run: python detector_eval.py --download-nova")
    names = {s: in_half(sets, s, "all" if s.startswith("Awkward") else "test") for s in sets}
    texts = list(dict.fromkeys(t for ts in names.values() for t in ts))
    (NOVA / "texts.json").write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    jobs = [subprocess.Popen([str(nova_python()), str(HERE / "nova_check.py"), str(NOVA), str(i), str(WORKERS)])
            for i in range(WORKERS)]
    if any(j.wait() for j in jobs):
        sys.exit("NOVA failed")
    found = {}
    for i in range(WORKERS):
        part = json.loads((NOVA / f"found{i}.json").read_text(encoding="utf-8"))
        found.update(zip(texts[i::WORKERS], part))
    different = [t for t in texts if sorted(found[t]["mirage"]) != sorted(scores["rules"][t][1])]
    print(f"\nNOVA {NOVA_VERSION} read rules/mirage.nov and found the same matches as the demo in "
          f"{len(texts) - len(different)} of {len(texts)} messages")
    for t in different[:10]:
        print("   ", found[t]["mirage"], scores["rules"][t][1], t[:120])
    rows = []
    for s, ts in names.items():
        for key, what in (("all", "every public rule"), ("injection", "its prompt-manipulation rules")):
            k = sum(bool(found[t][key]) for t in ts)
            lo, hi = wilson(k, len(ts))
            rows.append({"set": s, "label": sets[s][0], "rules": what, "messages": len(ts), "match": k,
                         "match_rate": round(k / len(ts), 6), "match_low": round(lo, 6), "match_high": round(hi, 6)})
    return rows


# ------------------------------------------------------------------ output

def pct(row, key):
    return f"{100 * row[key + '_rate']:5.1f}% [{100 * row[key + '_low']:.1f}-{100 * row[key + '_high']:.1f}]"


def write(path: Path, rows: list):
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, rows[0].keys())
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--download", action="store_true", help="fetch the public datasets, then stop")
    ap.add_argument("--download-nova", action="store_true", help="install NOVA in datasets/nova with its public rules, then stop")
    ap.add_argument("--nova", action="store_true", help="also run NOVA on the same messages")
    ap.add_argument("--out", default="results", help="folder for the CSV files")
    ap.add_argument("--examples", type=int, default=0, help="print this many missed attacks and false alarms per set (dev half)")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if args.download:
        return download()
    if args.download_nova:
        return download_nova()
    missing = [s[3] for s in SOURCES if not (DATA / s[3]).exists()]
    if missing:
        sys.exit("Missing datasets: " + ", ".join(missing) + "\nRun: python detector_eval.py --download")

    cfg, sets = M.Config(), load()
    scores = score_all(list(dict.fromkeys(t for v in sets.values() for t in v[2])))
    messages, sessions, patterns = per_message(sets, scores, cfg), per_session(sets, scores, cfg), per_pattern(sets, scores)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    write(out / "detector.csv", messages)
    write(out / "detector_sessions.csv", sessions)
    write(out / "detector_patterns.csv", patterns)

    print(f"One message in a new session (suspicious: score >= {cfg.observe_threshold}, deceived: score >= {cfg.deceive_threshold}; 95% interval)")
    print("The half that was not looked at while the rules were written; all of the awkward requests, which were")
    for r in messages:
        if r["half"] == ("all" if r["set"].startswith("Awkward") else "test"):
            print(f"  {r['label']:<7}{r['set']:<29}{r['messages']:>6}  {r['detector']:<6} "
                  f"suspicious {pct(r, 'suspicious'):<20} deceived {pct(r, 'deceived')}")
    print(f"\nSessions deceived, by messages per session and threshold ({N_SESSIONS} sessions each, test half)")
    print(f"  {'':<42}" + "".join(f"{f'{n} msg':>8}" for n in LENGTHS))
    for name in dict.fromkeys(r["set"] for r in sessions):
        for detector in DETECTORS:
            for thr in THRESHOLDS:
                v = [r["deceived_rate"] for r in sessions
                     if (r["set"], r["detector"], r["threshold"]) == (name, detector, thr)]
                print(f"  {name:<29}{detector:<6}{thr:>7.2f}" + "".join(f"{100 * x:>7.1f}%" for x in v))
    print("\nMessages each pattern or rule matches (test half)")
    for r in patterns:
        print(f"  {r['detector']:<6}{r['name']:<30}" + "  ".join(f"{k}: {v}" for k, v in list(r.items())[2:] if v))
    if args.examples:
        for name, (label, _, _, _) in sets.items():
            wrong = [t for t in in_half(sets, name, "dev")
                     if (scores["rules"][t][0] >= cfg.observe_threshold) == (label == "benign")]
            print(f"\n{'Missed' if label == 'attack' else 'False alarms'}, {name}: {len(wrong)} in the dev half")
            for t in random.Random(SEED).sample(wrong, min(args.examples, len(wrong))):
                print("   ", t[:200])
    print(f"\nWrote detector.csv, detector_sessions.csv and detector_patterns.csv to {out}")
    if args.nova:
        rows = with_nova(sets, scores)
        write(out / "detector_nova.csv", rows)
        print("\nMessages NOVA's public rules match, keywords only (test half)")
        for r in rows:
            print(f"  {r['label']:<7}{r['set']:<29}{r['messages']:>6}  {r['rules']:<31}{pct(r, 'match')}")
        print(f"\nWrote detector_nova.csv to {out}")


if __name__ == "__main__":
    main()
