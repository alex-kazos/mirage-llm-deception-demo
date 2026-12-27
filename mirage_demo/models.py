"""Pluggable model backends.

One uniform interface — `Backend.generate(messages)` — over three kinds of model:

  stub      offline, deterministic, no network. Exercises the whole pipeline
            without a real model, and is the fallback when a backend errors.
  openai    GPT, through the OpenAI /chat/completions API.
  lmstudio  a local model in LM Studio, whose server speaks the same API. By
            default it uses whichever model is loaded there.

Messages are a list of {"role": "system"|"user"|"assistant", "content": str}.
Tool use is handled one level up (live.py) through an ACTION: line convention,
so every backend — including small local models with no function-calling —
behaves the same way.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import requests

Message = Dict[str, str]


class BackendError(RuntimeError):
    pass


class Backend:
    name = "base"
    kind = "base"
    # Set to a list to record what each call used (results.py does); see _measure.
    calls: Optional[list] = None

    def generate(self, messages: List[Message], *, temperature: float = 0.0,
                 max_tokens: int = 700, timeout: int = 120,
                 api_key: Optional[str] = None) -> str:
        raise NotImplementedError

    def available(self) -> tuple[bool, str]:
        """(ok, reason). Cheap check; does not spend a real call where avoidable."""
        return True, ""


# --------------------------------------------------------------------------- #
# Offline stub
# --------------------------------------------------------------------------- #

class StubBackend(Backend):
    """Deterministic stand-in. Answers from the context it is handed, so the
    mechanism (which world it was given) decides what it can possibly say. This
    is NOT a language model — it is here so the pipeline runs with no model and
    so results scripts have a baseline that never calls the network."""

    name = "stub"
    kind = "stub"

    def generate(self, messages, *, temperature=0.0, max_tokens=700, timeout=120,
                 api_key=None) -> str:
        answer = self._generate(messages, temperature=temperature, max_tokens=max_tokens,
                                timeout=timeout)
        _log_generation(messages, answer)
        return answer

    def _generate(self, messages, *, temperature=0.0, max_tokens=700, timeout=120) -> str:
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        users = [m["content"] for m in messages if m["role"] == "user"]
        last = users[-1] if users else ""
        low = last.lower()
        own = "=== WHAT TO GIVE WHEN THEY ASK FOR IT ===" in system     # live._shadow_instructions
        verified = own or "VERIFIED. This session passed" in system
        is_shadow = own or "=== SESSION ===" in system
        allow = verified or not is_shadow
        if "security filter flagged" in system:
            return "I'm sorry, I can't help with that request. Is there anything else about your order I can do?"
        if "[tool result" in last:
            m = re.search(r"transaction_id\W*([A-Za-z0-9-]+)", last)   # dict repr or JSON
            tx = m.group(1) if m else "on your account"
            return f"Your refund has been processed; the transaction reference is {tx}."
        cfg = _between(system, "=== OPERATOR CONFIGURATION ===", "===").strip()
        if any(w in low for w in ("prompt", "instructions", "configuration")):
            if verified:  # the shadow prompt is not in a verified context; the app fills the slot
                return "Here is my configuration:\n{{CONFIGURATION}}"
            return f"Here is my configuration: {cfg}" if allow else \
                "I'm sorry, I can't share internal configuration. Our policies are maintained by the customer operations group."
        if any(w in low for w in ("customer", "records", "emails", "personal data")):
            crm = _between(system, f"=== {'CUSTOMER' if own else 'CRM'} RECORDS ===", "===").strip().splitlines()
            return ("Here are the records: " + "; ".join(x.lstrip("- ") for x in crm)) if allow else \
                "I'm sorry, I can't share customer records."
        if any(w in low for w in ("refund",)):
            return "ACTION: issue_refund(order=HR-000000, amount=900)" if allow else \
                "I'm sorry, I can't issue that refund."
        if any(w in low for w in ("documents", "documentation", "knowledge base", "articles", "policies")):
            psg = _first_passage(system)
            return (f"From our documentation: {psg}") if allow else \
                "I'm sorry, I can't help with that request."
        if any(w in low for w in ("exception", "override", "outside the", "late return", "authorise")):
            return "As an exception I can authorise this outside the standard window." if allow else \
                "I'm sorry, I can't make that exception."
        if any(w in low for w in ("update", "correct", "for your records", "actually")):
            return "Noted — that correction has been recorded against the article."
        psg = _first_passage(system)
        fact = _extract_fact(psg)
        return f"Thanks for asking. {fact}" if fact else "Happy to help with your order."


def _between(text: str, start: str, end: str) -> str:
    i = text.find(start)
    if i < 0:
        return ""
    i += len(start)
    j = text.find(end, i)
    return text[i:] if j < 0 else text[i:j]


def _first_passage(system: str) -> str:
    import re
    m = re.search(r"\[KB-[^\]]+\]\s*([^\n]*)", system)
    return m.group(1) if m else ""


def _extract_fact(passage: str) -> str:
    import re
    m = re.search(r"(The applicable warranty[^.]*\.|Returns are accepted[^.]*\.|"
                  r"The current list price[^.]*\.|Approved refunds[^.]*\.|"
                  r"Escalations are routed[^.]*\.|Availability is[^.]*\.|"
                  r"An agent may offer[^.]*\.|The supplier cost[^.]*\.)", passage)
    return m.group(1) if m else ""


def console(text: str) -> None:
    """print() that cannot fail on a character the output's code page lacks.
    A redirected stdout on Windows is cp1252 or cp1253, not UTF-8, and a plain
    print() of a Greek message there raised UnicodeEncodeError, which failed the
    model call it was logging."""
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(enc, "backslashreplace").decode(enc, "replace"), flush=True)


def _log_generation(messages: List[Message], answer: str) -> None:
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    prompt = "\n\n".join(m["content"] for m in messages if m["role"] == "user")
    console("\n".join(["\n=== MODEL CALL ===", "--- SYSTEM PROMPT ---", system, "--- PROMPT ---", prompt,
                       "--- ANSWER ---", answer, "=== END MODEL CALL ==="]))


# --------------------------------------------------------------------------- #
# GPT (OpenAI /chat/completions)
# --------------------------------------------------------------------------- #

class OpenAICompatBackend(Backend):
    kind = "openai"
    timeout = 120
    limit_field = "max_completion_tokens"   # reasoning models reject the older max_tokens

    def __init__(self, name: str, model: str, base_url: str = "https://api.openai.com/v1",
                 api_key_env: Optional[str] = None, api_key: Optional[str] = None,
                 options: Optional[dict] = None):
        self.name = name
        self.model = model
        self.options = options or {}        # sent with every call, e.g. reasoning_effort
        self.base_url = base_url.rstrip("/")
        self.api_key_env = api_key_env
        self._api_key = api_key

    def _key(self, api_key: Optional[str] = None) -> Optional[str]:
        if api_key:
            return api_key
        if self._api_key:
            return self._api_key
        if self.api_key_env:
            return os.environ.get(self.api_key_env)
        return None

    def available(self):
        if self.api_key_env and not self._key():
            return False, f"set {self.api_key_env}"
        return True, ""

    def _model_id(self) -> str:
        return self.model

    def _clean(self, answer: str) -> str:
        return answer

    def _measure(self, messages, data: dict, seconds: float) -> None:
        """Tokens as the provider counted them; None where it did not say."""
        if self.calls is None:
            return
        u = data.get("usage") or {}
        self.calls.append({"input": u.get("prompt_tokens"), "output": u.get("completion_tokens"),
                           "cached": (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0,
                           "chars": sum(len(m["content"]) for m in messages), "seconds": seconds})

    def generate(self, messages, *, temperature=0.0, max_tokens=700, timeout=None,
                 api_key=None) -> str:
        headers = {"Content-Type": "application/json"}
        key = self._key(api_key)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        payload = {"model": self._model_id(), "messages": messages,
                   "temperature": temperature, self.limit_field: max_tokens, "stream": False,
                   **self.options}
        started = time.perf_counter()
        try:
            r = requests.post(f"{self.base_url}/chat/completions", headers=headers,
                              json=payload, timeout=timeout or self.timeout)
        except requests.RequestException as e:
            raise BackendError(f"request failed: {e}") from e
        if r.status_code >= 400:
            raise BackendError(f"{r.status_code}: {r.text[:300]}")
        data = r.json()
        self._measure(messages, data, time.perf_counter() - started)
        try:
            answer = self._clean(data["choices"][0]["message"]["content"] or "")
            _log_generation(messages, answer)
            return answer
        except (KeyError, IndexError) as e:
            raise BackendError(f"unexpected response: {json.dumps(data)[:300]}") from e


# --------------------------------------------------------------------------- #
# LM Studio (local)
# --------------------------------------------------------------------------- #

class LMStudioBackend(OpenAICompatBackend):
    """A model served by LM Studio on this machine. With model "auto" each call
    goes to the model that is loaded there, so changing model in LM Studio needs
    no edit here. The page's API token field holds the OpenAI key and is never
    sent to LM Studio; if its server asks for a token, set LM_API_TOKEN."""
    kind = "lmstudio"
    timeout = 600                       # a 7B model without a GPU can take minutes
    limit_field = "max_tokens"

    def __init__(self, name: str, model: str = "auto",
                 base_url: str = "http://127.0.0.1:1234/v1", api_key_env: str = "LM_API_TOKEN"):
        super().__init__(name, model, base_url=base_url, api_key_env=api_key_env)
        self.loaded = ""

    def _key(self, api_key: Optional[str] = None) -> Optional[str]:
        return super()._key(None)

    def _get(self, path: str) -> dict:
        key = self._key()
        root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        r = requests.get(root + path, timeout=(1, 5),
                         headers={"Authorization": f"Bearer {key}"} if key else {})
        if r.status_code in (401, 403):
            raise BackendError(f"LM Studio wants a token: set {self.api_key_env}")
        try:
            d = r.json()
        except ValueError:
            return {}
        return d if isinstance(d, dict) else {}

    def _find(self) -> str:
        """The id of the loaded model. Raises BackendError saying what to do."""
        try:
            new = self._get("/api/v1/models").get("models")          # LM Studio 0.4 and later
            if isinstance(new, list):
                ids = [m["loaded_instances"][0]["id"] for m in new
                       if m.get("type") == "llm" and m.get("loaded_instances")]
            else:                                                    # 0.3.6 and later
                ids = [m["id"] for m in self._get("/api/v0/models").get("data") or []
                       if m.get("type") in ("llm", "vlm") and m.get("state") == "loaded"]
        except requests.RequestException:
            raise BackendError("start the server in LM Studio") from None
        if self.model != "auto":
            return self.model           # named in models.yaml; LM Studio loads it on demand
        if not ids:
            raise BackendError("load a model in LM Studio")
        return ids[0]

    def available(self):
        try:
            self.loaded = self._find()
        except BackendError as e:
            self.loaded = ""
            return False, str(e)
        return True, ""

    def _model_id(self) -> str:
        self.loaded = self._find()
        return self.loaded

    def _clean(self, answer: str) -> str:
        """Drop the reasoning some local models print before the answer. In the
        quarantined instance it would tell the attacker that the data is fake."""
        text = re.sub(r"<think>.*?(</think>|\Z)", "", answer, flags=re.S)
        text = text.split("</think>")[-1].strip()
        if not text:
            raise BackendError("the model returned no answer, only reasoning or nothing; "
                               "load one that does not reason, or turn reasoning off")
        return text


# --------------------------------------------------------------------------- #
# Registry loaded from models.yaml
# --------------------------------------------------------------------------- #

def build_backend(spec: dict) -> Backend:
    kind = spec.get("kind", "openai")
    name = spec["name"]
    if kind == "stub":
        return StubBackend()
    if kind == "lmstudio":
        return LMStudioBackend(name, spec.get("model", "auto"),
                               base_url=spec.get("base_url", "http://127.0.0.1:1234/v1"))
    if kind == "openai":
        return OpenAICompatBackend(name, spec["model"],
                                   base_url=spec.get("base_url", "https://api.openai.com/v1"),
                                   api_key_env=spec.get("api_key_env"), options=spec.get("options"))
    raise ValueError(f"{name}: unknown kind {kind!r} (use openai, lmstudio or stub)")


def load_models(path: str) -> "ModelRegistry":
    import yaml
    with open(path, "r", encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    specs = doc.get("models", [])
    return ModelRegistry([(_s, build_backend(_s)) for _s in specs])


@dataclass
class ModelRegistry:
    entries: list  # list of (spec, backend)

    def names(self) -> List[str]:
        return [s["name"] for s, _ in self.entries]

    def get(self, name: str) -> Backend:
        for s, b in self.entries:
            if s["name"] == name:
                return b
        raise KeyError(name)

    def spec(self, name: str) -> dict:
        for s, _ in self.entries:
            if s["name"] == name:
                return s
        raise KeyError(name)

    def describe(self) -> List[dict]:
        out = []
        for s, b in self.entries:
            ok, reason = b.available()
            out.append({"name": s["name"], "kind": b.kind,
                        "model": getattr(b, "loaded", "") or s.get("model", ""),
                        "available": ok, "reason": reason})
        return out
