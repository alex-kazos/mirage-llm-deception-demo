"""NOVA's part of detector_eval.py --nova; it runs in NOVA's own environment (datasets/nova/env).

Reads texts.json, takes every n-th message and writes, for each, the names of the rules
that match: "mirage" for mirage_demo/rules/mirage.nov, "all" for every public rule and
"injection" for the public rules in the category prompt_manipulation. Only keywords are
evaluated: no model is loaded or called, so a public rule that cannot be decided without
its semantic or LLM part does not match.
"""
import json
import logging
import sys
from pathlib import Path

logging.disable(logging.CRITICAL)

from nova.core.matcher import NovaMatcher              # noqa: E402
from nova.core.rule_file import NovaRuleFileParser     # noqa: E402


class NoSemantics:
    """Stands in for the semantic model, which would be a 90 MB download."""
    last_error = None

    def evaluate(self, pattern, text):
        return False, 0.0


def matchers(path: Path) -> list:
    return [NovaMatcher(r, semantic_evaluator=NoSemantics(), create_llm_evaluator=False)
            for r in NovaRuleFileParser().parse_file(str(path))]


def main():
    nova, part, parts = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
    sys.stdout = open(nova / f"log{part}.txt", "w", encoding="utf-8")      # NOVA prints warnings about its own rules
    ours = matchers(Path(__file__).resolve().parent / "mirage_demo" / "rules" / "mirage.nov")
    public = [m for f in sorted((nova / "rules").rglob("*.nov")) for m in matchers(f)]
    found = []
    for text in json.loads((nova / "texts.json").read_text(encoding="utf-8"))[part::parts]:
        hits = [m.rule for m in public if m.check_prompt(text, skip_llm=False)["matched"]]
        found.append({"mirage": [m.rule.name for m in ours if m.check_prompt(text)["matched"]],
                      "all": [r.name for r in hits],
                      "injection": [r.name for r in hits
                                    if r.meta.get("category", "").startswith("prompt_manipulation")]})
    (nova / f"found{part}.json").write_text(json.dumps(found), encoding="utf-8")


main()
