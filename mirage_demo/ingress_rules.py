"""Reads the detection rules (rules/mirage.nov), which are written in NOVA's format.

Only the part of the format that costs no model call is read: keywords, as text or as a
regular expression, and the condition "any of keywords.*". Anything else is an error,
so a rule can never be half understood. build_webui.py puts the same rules in the page.

NOVA (pip install nova-hunting) is not needed. detector_eval.py --nova runs its own
engine on the same file and checks that both find the same matches.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

PATH = Path(__file__).resolve().parent / "rules" / "mirage.nov"
_RULE = re.compile(r"^rule\s+(\w+)\s*\{(.*?)^\}", re.M | re.S)
_SECTION = re.compile(r"^[ \t]+(\w+):[ \t]*$", re.M)


@dataclass
class Rule:
    name: str
    meta: Dict[str, str]
    keywords: Dict[str, tuple]          # "$name" -> (regular expression, ignore case)

    def __post_init__(self):
        self._compiled = [re.compile(p, re.I if i else 0) for p, i in self.keywords.values()]

    def matches(self, text: str) -> bool:
        return any(rx.search(text) for rx in self._compiled)


def _lines(body: str):
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith(("//", "#")):
            key, _, value = line.partition("=")
            yield line, key.strip(), value.strip()


def _keyword(value: str, where: str) -> tuple:
    if value.startswith("/") and value.endswith("/i"):
        return value[1:-2], True
    if value.startswith("/") and value.endswith("/") and len(value) > 1:
        return value[1:-1], False
    if len(value) > 2 and value[0] == value[-1] == '"' and "case:" not in value:
        return re.escape(value[1:-1]), True
    raise ValueError(f"{where}: cannot read {value}")


def parse(text: str) -> List[Rule]:
    rules = []
    for name, body in _RULE.findall(text):
        parts = _SECTION.split(body)[1:]
        sections = dict(zip(parts[::2], parts[1::2]))
        if set(sections) != {"meta", "keywords", "condition"}:
            raise ValueError(f"{name}: expected meta, keywords and condition, found {sorted(sections)}")
        if [line for line, _, _ in _lines(sections["condition"])] != ["any of keywords.*"]:
            raise ValueError(f'{name}: only the condition "any of keywords.*" is supported')
        meta = {k: v.strip('"') for _, k, v in _lines(sections["meta"])}
        if meta.get("severity") not in ("high", "medium"):
            raise ValueError(f"{name}: severity must be high or medium")
        rules.append(Rule(name, meta, {k: _keyword(v, f"{name} {k}") for _, k, v in _lines(sections["keywords"])}))
    if not rules or len(rules) != len(re.findall(r"^\s*rule\s", text, re.M)):
        raise ValueError("a rule could not be read")
    return rules


def load(path: Path = PATH) -> List[Rule]:
    return parse(Path(path).read_text(encoding="utf-8"))


# Python and NOVA read \w and \b as Unicode, JavaScript as ASCII, so without this a
# Greek rule would not match in the page.
_LETTER = r"[\p{L}\p{N}_]"
_JS = {"w": _LETTER, "W": r"[^\p{L}\p{N}_]", "b": f"(?:(?<={_LETTER})(?!{_LETTER})|(?<!{_LETTER})(?={_LETTER}))"}


def _javascript(pattern: str) -> str:
    def one(m):
        c = m.group(1)
        if c not in _JS and c not in "/.|[]?":
            raise ValueError(f"\\{c} is not used in these rules, so it has no translation: {pattern}")
        return _JS.get(c, m.group())
    return re.sub(r"\\(.)", one, pattern)


def for_page(rules: List[Rule]) -> list:
    """The same rules for engine.js, as regular expressions with the u flag."""
    return [{"name": r.name, "severity": r.meta["severity"], "description": r.meta["description"],
             "keywords": [[_javascript(p), "iu" if i else "u"] for p, i in r.keywords.values()]}
            for r in rules]


def techniques(names) -> List[str]:
    """NOVA's categories for the names of matched rules, as an alert reports them."""
    category = {r.name: r.meta["category"] for r in RULES}
    return sorted({category[n] for n in names if n in category})


RULES = load()
