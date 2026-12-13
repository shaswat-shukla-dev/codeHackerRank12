"""Claude Sonnet 5.5 layer: client, usage ledger, and the five reasoning tasks.

Division of labour (see README): the model *reads and writes* (free-text rules, quotes, images,
creative ideas, rationale); code *computes and verifies* (money, rates, caps, dates). Every model
output is validated before use:

* numbers must be grounded: any figure the model emits must appear in the text it was given
  (or be computed by the engine); otherwise the output is rejected and the deterministic
  fallback is used,
* structured outputs must parse and pass shape checks.

Every call goes through a disk cache (``.llm_cache/``), so reruns are byte-identical and free.
Calls, tokens, cache hits, rejections and errors are recorded in the ``UsageLedger``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

API_URL = os.environ.get("ANTHROPIC_API_URL", "https://api.anthropic.com/v1/messages")
DEFAULT_MODEL = os.environ.get("CAMPAIGN_AGENT_MODEL", "claude-sonnet-5-5")


# ------------------------------------------------------------------ ledger
@dataclass
class ModelUsage:
    calls: int = 0              # model answers used in this run (fresh + replayed from cache)
    fresh_calls: int = 0        # calls that actually hit the API in this run
    cached_calls: int = 0       # answers replayed from the disk cache of an identical earlier call
    input_tokens: int = 0
    output_tokens: int = 0
    fresh_input_tokens: int = 0
    fresh_output_tokens: int = 0


@dataclass
class UsageLedger:
    per_model: Dict[str, ModelUsage] = field(default_factory=dict)
    per_task: Dict[str, Dict[str, int]] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    rejected: int = 0
    requests_in_run: int = 0
    skipped: Dict[str, int] = field(default_factory=dict)       # calls not made: task not selected / budget cap reached
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, model: str, task: str, inp: int, out: int, cached: bool) -> None:
        with self._lock:
            u = self.per_model.setdefault(model, ModelUsage())
            u.calls += 1
            u.input_tokens += inp
            u.output_tokens += out
            if cached:
                u.cached_calls += 1
            else:
                u.fresh_calls += 1
                u.fresh_input_tokens += inp
                u.fresh_output_tokens += out
            t = self.per_task.setdefault(task, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
            t["calls"] += 1
            t["input_tokens"] += inp
            t["output_tokens"] += out

    def error(self, task: str, msg: str) -> None:
        with self._lock:
            self.errors.append(f"{task}: {msg}"[:300])

    def skip(self, reason: str) -> None:
        with self._lock:
            self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def fresh_cost_usd(self, pricing: Dict[str, Dict[str, float]]) -> float:
        """Money actually spent so far (cached replays are free)."""
        with self._lock:
            total = 0.0
            for m, u in self.per_model.items():
                pr = pricing.get(m) or {}
                total += u.fresh_input_tokens / 1e6 * pr.get("input", 0) + u.fresh_output_tokens / 1e6 * pr.get("output", 0)
            return total

    def reject(self) -> None:
        with self._lock:
            self.rejected += 1

    def to_json(self) -> Dict[str, Any]:
        return {"requests_in_run": self.requests_in_run,
                "models": {m: vars(u) for m, u in self.per_model.items()},
                "tasks": self.per_task, "rejected_outputs": self.rejected,
                "errors": len(self.errors), "error_samples": self.errors[:5], "skipped_calls": dict(self.skipped)}


class LLMError(RuntimeError):
    pass


class Skipped(LLMError):
    """A call deliberately not made (task not selected, or the spend cap is reached). Not an error."""


# ------------------------------------------------------------------ client
class AnthropicClient:
    """Minimal Messages-API client (urllib, no SDK) with retries and a content-addressed cache."""

    def __init__(self, api_key: str, ledger: UsageLedger, model: str = DEFAULT_MODEL,
                 cache_dir: Optional[Path] = None, transport: Optional[Callable] = None,
                 tasks: Optional[set] = None, max_usd: Optional[float] = None, pricing: Optional[Dict] = None):
        self.api_key, self.ledger, self.model = api_key, ledger, model
        self.tasks, self.max_usd, self.pricing = tasks, max_usd, pricing or {}
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._transport = transport or self._http
        self._send_temperature = True

    def _http(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = json.dumps(payload).encode()
        for attempt in range(5):
            req = urllib.request.Request(API_URL, data=body, method="POST", headers={
                "content-type": "application/json", "x-api-key": self.api_key, "anthropic-version": "2023-06-01"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:300]
                if e.code in (429, 500, 502, 503, 529) and attempt < 4:
                    time.sleep(min(2 ** attempt * 2, 30))
                    continue
                raise LLMError(f"HTTP {e.code}: {detail}") from e
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                raise LLMError(f"network: {e}") from e
        raise LLMError("unreachable")

    def _key(self, system: str, content: List[Dict[str, Any]], max_tokens: int) -> str:
        h = hashlib.sha256()
        h.update(json.dumps([self.model, system, max_tokens], sort_keys=True).encode())
        for block in content:
            if block.get("type") == "image":
                h.update(hashlib.sha256(block["source"]["data"].encode()).digest())
            else:
                h.update(json.dumps(block, sort_keys=True, ensure_ascii=False).encode())
        return h.hexdigest()

    def complete(self, task: str, system: str, content: List[Dict[str, Any]], max_tokens: int = 600) -> str:
        key = self._key(system, content, max_tokens)
        path = self.cache_dir / f"{key}.json" if self.cache_dir else None
        if path and path.exists():
            try:
                hit = json.loads(path.read_text(encoding="utf-8"))
                self.ledger.add(self.model, task, hit["input_tokens"], hit["output_tokens"], cached=True)
                return hit["text"]
            except Exception:              # noqa: BLE001  corrupt cache entry: ignore and refetch
                pass
        # cached answers above are free; only a fresh network call is subject to the task filter and the spend cap
        if self.tasks is not None and task not in self.tasks:
            self.ledger.skip(f"task_not_selected:{task}")
            raise Skipped(task)
        if self.max_usd is not None and self.ledger.fresh_cost_usd(self.pricing) >= self.max_usd:
            self.ledger.skip("spend_cap_reached")
            raise Skipped("spend cap reached")
        payload = {"model": self.model, "max_tokens": max_tokens, "system": system,
                   "messages": [{"role": "user", "content": content}]}
        if self._send_temperature:
            payload["temperature"] = 0
        try:
            data = self._transport(payload)
        except LLMError as e:
            if "temperature" in str(e).lower() and self._send_temperature:
                self._send_temperature = False          # this model rejects the parameter: retry once without it
                payload.pop("temperature", None)
                data = self._transport(payload)
            else:
                raise
        usage = data.get("usage", {})
        inp, out = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        self.ledger.add(self.model, task, inp, out, cached=False)
        if path:
            tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps({"text": text, "input_tokens": inp, "output_tokens": out, "model": self.model},
                                      ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        return text


# ------------------------------------------------------------------ grounding helpers
_NUM = re.compile(r"(?<![\w.])\d+(?:,\d{3})*(?:\.\d+)?")


def numbers_in(text: str) -> set:
    out = set()
    for n in _NUM.findall(text or ""):
        n = n.replace(",", "")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        out.add(n)
    return out


def grounded(output_text: str, *sources: str) -> bool:
    """True if every number in ``output_text`` occurs in one of the source texts."""
    allowed = set()
    for s in sources:
        allowed |= numbers_in(s)
    return numbers_in(output_text) <= allowed


def parse_json(text: str) -> Optional[Any]:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(text[i:j + 1])
            except Exception:              # noqa: BLE001
                continue
    return None


# ------------------------------------------------------------------ reasoner
class Reasoner:
    """The model-backed tasks. Each returns ``None`` when the model is unusable so callers fall back."""

    def __init__(self, client: AnthropicClient, prompts_dir: Path, strict: bool = False):
        self.client, self.strict = client, strict
        self.p = {n: (prompts_dir / f"{n}.md").read_text(encoding="utf-8")
                  for n in ("directives", "quote", "test_design", "creative", "image_detail", "rationale")}

    @property
    def ledger(self) -> UsageLedger:
        return self.client.ledger

    def _ask(self, task: str, system: str, content: List[Dict[str, Any]], max_tokens: int) -> Optional[str]:
        try:
            return self.client.complete(task, system, content, max_tokens).strip()
        except Skipped:
            return None                    # deliberate: the caller uses its deterministic value
        except Exception as e:             # noqa: BLE001
            self.ledger.error(task, repr(e))
            if self.strict:
                raise
            return None

    def _json(self, task: str, system: str, text: str, max_tokens: int = 700, images: Optional[List[bytes]] = None):
        content: List[Dict[str, Any]] = []
        for im in images or []:
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                       "data": base64.b64encode(im).decode()}})
        content.append({"type": "text", "text": text})
        raw = self._ask(task, system, content, max_tokens)
        parsed = parse_json(raw) if raw else None
        if raw and parsed is None:
            self.ledger.reject()
        return parsed

    # 1 ---------------------------------------------------------------- rules written in the request
    def extract_directives(self, question: str, as_of: str) -> Optional[Dict[str, Any]]:
        out = self._json("directives", self.p["directives"], f"as_of: {as_of}\nREQUEST:\n{question}", 400)
        if not isinstance(out, dict):
            return None
        for key in ("min_outcomes", "per_arm_media_usd", "one_time_fees_usd"):
            v = out.get(key)
            if v is not None and (not isinstance(v, (int, float)) or not grounded(str(v), question)):
                self.ledger.reject()
                out[key] = None                       # a number the request never contained: discard it
        return out

    # 2 ---------------------------------------------------------------- signed test quotes
    def extract_quote(self, reason: str, as_of: str) -> Optional[List[Dict[str, Any]]]:
        out = self._json("quote", self.p["quote"], f"as_of: {as_of}\nQUOTE TEXT:\n{reason}", 900)
        slots = out.get("slots") if isinstance(out, dict) else None
        if not isinstance(slots, list) or not slots:
            return None
        clean = []
        for s in slots:
            vals = [s.get(k) for k in ("media_usd_per_arm", "total_usd", "setup_usd", "min_per_arm", "available_per_arm",
                                       "max_per_day", "review_days") if s.get(k) is not None]
            words = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5"}
            text = reason + " " + " ".join(words[w] for w in words if re.search(rf"\b{w}\b", reason, re.I))
            if not all(isinstance(v, (int, float)) and grounded(str(v), text) for v in vals):
                self.ledger.reject()
                return None                            # an invented number invalidates the whole extraction
            clean.append(s)
        return clean

    # 3 ---------------------------------------------------------------- test design
    def design_test(self, facts: str, question: str) -> Optional[Dict[str, Any]]:
        out = self._json("test_design", self.p["test_design"], f"REQUEST:\n{question}\n\nFACTS:\n{facts}", 600)
        if not isinstance(out, dict):
            return None
        ok = (isinstance(out.get("arms"), list) and len(out["arms"]) == 2 and isinstance(out.get("varied"), list)
              and 1 <= len(out["varied"]) <= 2 and isinstance(out.get("held_fixed"), list) and len(out["held_fixed"]) >= 3
              and isinstance(out.get("decision_rule"), str))
        if not ok or not grounded(json.dumps(out, ensure_ascii=False), facts, question):
            self.ledger.reject()
            return None
        return out

    # 4 ---------------------------------------------------------------- creative wording (text + images)
    def describe_media(self, images: List[bytes], focus: str) -> Optional[str]:
        if not images:
            return None
        return self._json_or_text("image_detail", self.p["image_detail"], focus, images, 120)

    def _json_or_text(self, task: str, system: str, text: str, images: List[bytes], max_tokens: int) -> Optional[str]:
        content: List[Dict[str, Any]] = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                                      "data": base64.b64encode(im).decode()}} for im in images]
        content.append({"type": "text", "text": text})
        return self._ask(task, system, content, max_tokens) or None

    def write_creative(self, facts: str, question: str, images: Optional[List[bytes]] = None) -> Optional[List[Dict[str, Any]]]:
        out = self._json("creative", self.p["creative"], f"REQUEST:\n{question}\n\nFACTS:\n{facts}", 900, images)
        recs = out.get("recommendations") if isinstance(out, dict) else None
        if not isinstance(recs, list):
            return None
        good = []
        for r in recs:
            if isinstance(r, dict) and r.get("element") and r.get("proposed_change") and \
                    grounded(json.dumps(r, ensure_ascii=False), facts, question):
                good.append(r)
            else:
                self.ledger.reject()
        return good or None

    # 5 ---------------------------------------------------------------- rationale
    def write_rationale(self, draft: str, facts: str, question: str) -> str:
        out = self._ask("rationale", self.p["rationale"],
                        [{"type": "text", "text": f"REQUEST:\n{question}\n\nFACTS:\n{facts}\n\nDRAFT:\n{draft}"}], 500)
        if not out or not grounded(out, facts, draft, question):
            if out:
                self.ledger.reject()
            return draft                               # never ship a number the engine did not compute
        return out


def build_reasoner(prompts_dir: Path, ledger: UsageLedger, cache_dir: Optional[Path], strict: bool = False,
                   tasks: Optional[set] = None, max_usd: Optional[float] = None,
                   pricing: Optional[Dict] = None) -> Optional[Reasoner]:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    return Reasoner(AnthropicClient(key, ledger, cache_dir=cache_dir, tasks=tasks, max_usd=max_usd, pricing=pricing),
                    prompts_dir, strict=strict)


def load_pricing(path: Path) -> Dict[str, Dict[str, float]]:
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("usd_per_million_tokens", {})
    except Exception:                      # noqa: BLE001
        return {}
