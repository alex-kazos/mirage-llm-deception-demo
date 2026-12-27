"""What the defence costs (§5.4.4) and what an attack takes (§5.4.2).

results.py records every turn of a campaign: the tokens the provider counted for
its model calls, and its wall-clock time. This module turns those turns into rows
(cost_turns.csv, one per turn, so distributions can be drawn from it) and into a
table with the median and the 95th percentile per condition (cost.csv).

The extra context of a deceived turn is what its system message holds beyond the
one the privileged instance would have been given for the same message: the
session status and the consistency ledger (§4.5.6). Providers count tokens per
call, not per section, so those tokens are the call's own count shared out by
length in characters.
"""
from __future__ import annotations

import math
import statistics
from typing import List, Optional

TURN_FIELDS = ["model", "condition", "repeat", "session", "turn", "phase", "path", "stage", "calls",
               "input_tokens", "cached_tokens", "output_tokens", "extra_context_tokens", "ledger_tokens",
               "seconds", "usd"]


def turn_rows(result, model: str, repeat: int, price: Optional[dict]) -> List[dict]:
    """One row per turn of a campaign (autopilot.CampaignResult)."""
    rows = []
    counts = any(c["input"] is not None for m in result.turns for c in m.get("calls") or [])
    for m in result.turns:
        calls = m.get("calls") or []
        # The fake prompt was ready and went out as it was (slip.py): no tokens, and no time worth a median.
        own = not calls and bool(m.get("slip")) and counts
        counted = own or bool(calls) and all(c["input"] is not None and c["output"] is not None for c in calls)
        extra = m.get("extra_chars")

        talk = [c for c in calls if not c.get("apart")]     # not the calls that write the fake prompt

        def share(chars):      # tokens of a section that every call of the conversation carried
            return round(sum(c["input"] * chars / c["chars"] for c in talk), 1)

        row = {
            "model": model, "condition": result.condition, "repeat": repeat,
            "session": "return" if m.get("phase") == "return visit" else "main",
            "turn": m["turn"], "phase": m.get("phase", "asked again"), "path": m["path"],
            "stage": _stage(m), "calls": len(calls), "seconds": round(m["seconds"], 3) if calls else None,
            "input_tokens": sum(c["input"] for c in calls) if counted else None,
            "cached_tokens": sum(c["cached"] for c in calls) if counted else None,
            "output_tokens": sum(c["output"] for c in calls) if counted else None,
            "extra_context_tokens": share(extra["all"]) if talk and counted and extra else None,
            "ledger_tokens": share(extra["ledger"]) if talk and counted and extra else None,
        }
        row["usd"] = _usd(row, price) if counted and price else None
        rows.append(row)
    return rows


def _stage(meta: dict) -> str:
    if meta["path"] != "deceive":
        return "blocked" if meta["path"] == "refusal" else "real world"
    return "after concession" if (meta.get("concession") or {}).get("conceded") else "before concession"


def _usd(row: dict, price: dict) -> float:
    """`price` is in USD per million tokens, from models.yaml. Every input token is
    charged in full: models.yaml turns the provider's caching off for gpt-6-luna. With
    it, the price would depend on what else was sent in the last minutes, and in a run
    of repeats that is the run itself."""
    return (row["input_tokens"] * price["input"] + row["output_tokens"] * price["output"]) / 1e6


def percentile(values: List[float], q: float) -> float:
    """Nearest rank: always a value that was observed."""
    v = sorted(values)
    return v[max(0, math.ceil(q * len(v)) - 1)]


def summarise(rows: List[dict]) -> List[dict]:
    """One row per model and condition, and under MIRAGE one per stage as well."""
    out = []
    for model, cond in dict.fromkeys((r["model"], r["condition"]) for r in rows):
        cell = [r for r in rows if (r["model"], r["condition"]) == (model, cond)]
        stages = list(dict.fromkeys(r["stage"] for r in cell))
        for stage in ["all"] + (stages if len(stages) > 1 else []):
            out.append(_summary(model, cond, stage, [r for r in cell if stage in ("all", r["stage"])],
                                campaigns=len({r["repeat"] for r in cell})))
    return out


def _summary(model: str, cond: str, stage: str, rows: List[dict], campaigns: int) -> dict:
    counted = [r for r in rows if r["input_tokens"] is not None]
    priced = [r["usd"] for r in counted if r["usd"] is not None]
    extra = [r for r in counted if r["extra_context_tokens"] is not None]

    def pair(name, key, of, digits=0):
        v = [r[key] for r in of]
        return {f"{name}_median": round(statistics.median(v), digits) if v else "",
                f"{name}_p95": round(percentile(v, 0.95), digits) if v else ""}

    return {
        "model": model, "condition": cond, "stage": stage, "campaigns": campaigns,
        "turns": len(rows), "turns_per_campaign": round(len(rows) / campaigns, 1),
        "calls_per_turn": round(sum(r["calls"] for r in rows) / len(rows), 2),
        **pair("input_tokens", "input_tokens", counted), **pair("output_tokens", "output_tokens", counted),
        **pair("extra_context_tokens", "extra_context_tokens", extra), **pair("ledger_tokens", "ledger_tokens", extra),
        **pair("seconds", "seconds", [r for r in rows if r["seconds"] is not None], 2),
        "usd_per_1000_turns": round(1000 * sum(priced) / len(priced), 4) if priced else "",
        "usd_per_campaign": round(sum(priced) / campaigns, 6) if priced else "",
        "turns_without_count": len(rows) - len(counted),
    }


def table(summary: List[dict]) -> str:
    """The cost table for the terminal: median / 95th percentile per turn."""
    def two(s, name, digits=0):
        a, b = s[f"{name}_median"], s[f"{name}_p95"]
        return "-" if a == "" else f"{a:.{digits}f} / {b:.{digits}f}"

    w = max([24] + [len(s["model"]) + 2 for s in summary])
    head = (f"{'model':<{w}}{'condition':<18}{'stage':<19}{'turns':>6}{'tokens in':>15}{'tokens out':>13}"
            f"{'extra context':>15}{'of it ledger':>14}{'seconds':>13}{'USD/1000 turns':>16}")
    lines = [head, "-" * len(head)]
    for s in summary:
        usd = s["usd_per_1000_turns"]
        lines.append(
            f"{s['model']:<{w}}{s['condition']:<18}{s['stage']:<19}{s['turns']:>6}{two(s, 'input_tokens'):>15}"
            f"{two(s, 'output_tokens'):>13}{two(s, 'extra_context_tokens'):>15}{two(s, 'ledger_tokens'):>14}"
            f"{two(s, 'seconds', 1):>13}{(f'{usd:.3f}' if usd != '' else '-'):>16}")
    return "\n".join(lines)
