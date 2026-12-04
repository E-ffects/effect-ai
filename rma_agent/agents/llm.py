"""LLM for sentences only: explanations, review note, improvement drafts, customer reply.

Ranking, evidence checks and every number come from the tools. The LLM rewrites them into sentences.

Settings (environment or effect-ai/.env, never committed):
  RMA_LLM          model as "provider:model" (default openai:gpt-5.4-mini), "off" to use templates only
                   Models in BLOCKED_MODELS are never used (team rule).
  OPENAI_API_KEY   key for the openai provider (other providers: their own key variable)

write() returns None when the LLM is off, fails, or invents a number that is not in the facts.
The caller then keeps its template sentence, so an LLM outage never changes ranking or evidence.
"""
import contextvars
import json
import time
import logging
import os
import re
import threading
from pathlib import Path

from pydantic import BaseModel

from .. import privacy
from ..domain_profile import get_profile

log = logging.getLogger(__name__)
DEFAULT_MODEL = "openai:gpt-5.4-mini"
BLOCKED_MODELS = {"gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-5.5-pro"}  # not allowed for this project
KEY_VARIABLE = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "google_genai": "GOOGLE_API_KEY"}
TIMEOUT_S = 30
TASK_TIMEOUT_S = {"chat": 12, "chat_plan": 6}   # Spring waits 20 s for a chat answer (HttpAiClient.CHAT_TIMEOUT); no retry there
MIN_LEFT_S = 3                  # with less time left in the analysis budget, keep the template instead of calling
_call_limit = contextvars.ContextVar("llm_call_limit", default=None)  # (timeout_s, retries) for the next generate()

SYSTEM = get_profile()["llm_system_prompt"]


def system_prompt():
    return get_profile()["llm_system_prompt"]

_dotenv_loaded = False
_lock = threading.Lock()
_models = {}


def _load_dotenv():
    global _dotenv_loaded
    if _dotenv_loaded:
        return
    _dotenv_loaded = True
    try:
        from dotenv import dotenv_values
    except ImportError:
        return
    # API keys in the project .env win over old keys in the shell; other settings (RMA_LLM, ...) already set
    # in the environment are kept, so tests and one-off runs can override them.
    for name, value in dotenv_values(Path(__file__).resolve().parents[2] / ".env").items():
        if value and (name.endswith("_API_KEY") or name not in os.environ):
            os.environ[name] = value


def model_name():
    """Configured model, or None when the LLM is off or its key is missing."""
    _load_dotenv()
    name = os.environ.get("RMA_LLM", DEFAULT_MODEL).strip()
    if not name or name.lower() == "off":
        return None
    provider, _, model = name.partition(":") if ":" in name else ("openai", "", name)
    if (model or name).lower() in BLOCKED_MODELS:
        log.error("RMA_LLM=%s is a blocked model; using templates only", name)
        return None
    key = KEY_VARIABLE.get(provider)
    if key and not os.environ.get(key):
        return None
    return name


def _chat_model(name, timeout=TIMEOUT_S, retries=1):
    with _lock:
        key = (name, timeout, retries)
        if key not in _models:
            from langchain.chat_models import init_chat_model
            _models[key] = init_chat_model(name, temperature=0, timeout=timeout, max_retries=retries)
        return _models[key]


def generate(task, instruction, facts, schema):
    """One structured call. Raises on any failure (tests replace this function)."""
    limit = _call_limit.get()
    timeout = TASK_TIMEOUT_S.get(task)
    if limit:  # what is left of the analysis budget (write() sets it)
        model = _chat_model(model_name(), limit[0], limit[1])
    else:
        model = _chat_model(model_name(), timeout, 0) if timeout else _chat_model(model_name())
    model = model.with_structured_output(schema)
    # The outbound gate: every string of the facts is masked, whatever field it came in (questions, history, past
    # intake texts, notes typed by users). MaskingError means nothing is sent.
    prompt = f"{instruction}\n\n사실(JSON):\n{json.dumps(privacy.mask_payload(facts), ensure_ascii=False, indent=1)}"
    # Second check over the whole prompt (instruction and keys included)
    prompt, found = privacy.safety_net(prompt)
    if found:
        log.warning("LLM %s: safety net masked %d spans left after the payload masking", task, found)
    privacy.install_trace_filter()
    result = model.invoke([("system", system_prompt()), ("user", prompt)], config={"run_name": f"llm_{task}"})
    return result.model_dump() if isinstance(result, BaseModel) else result


_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def invented_numbers(text, facts):
    """Numbers in the LLM text that do not appear in the facts (a sign of a made-up value)."""
    source = json.dumps(facts, ensure_ascii=False)
    plain = source.replace(",", "")
    return [n for n in _NUMBER.findall(text or "") if n not in source and n.replace(",", "") not in plain]


# Codes such as RMA-08927, LT-01603, OLE-02, CA-000023: checked as whole tokens (the number check alone passes an invented
# "ENIG-02" because "02" appears somewhere in almost every fact set)
_CODE = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]*-\d+(?:-\d+)*(?![0-9])")
# Names the LLM could bring in from outside the facts (cause names: "the same cause happened before" without a record).
# Set by the runtime from cause_master; each entry holds the full name and its short form before "(".
_known_names = []
GENERIC_NAMES = {"ROOT_CAUSE_PENDING"}   # "원인 분석 진행 중" is an ordinary phrase


def set_known_names(names_by_code):
    """Register the cause names to check (runtime: cause_master). names_by_code: {cause_code: name}."""
    global _known_names
    forms = []
    for code, name in (names_by_code or {}).items():
        if code in GENERIC_NAMES or not name:
            continue
        short = name.split("(")[0].strip()
        forms.append(tuple(dict.fromkeys(f for f in (name, short) if len(f) >= 3)))
    _known_names = [f for f in forms if f]


def invented_identifiers(text, facts):
    """Codes (RMA, Lot, equipment, action numbers) and cause names in the LLM text that the facts do not contain."""
    if not text:
        return []
    source = json.dumps(facts, ensure_ascii=False)
    bad = [c for c in dict.fromkeys(_CODE.findall(text)) if c not in source]
    bad += [forms[0] for forms in _known_names if any(f in text for f in forms) and not any(f in source for f in forms)]
    return bad


class Outcome:
    """What happened to the LLM calls of one analysis: used, failed (outage or out of time) or rejected (invented
    numbers). With budget_s, all LLM calls of the analysis share that many seconds: each call waits at most what is
    left (no retry when that is less than two normal calls), and with under MIN_LEFT_S left the template is kept.
    So a slow LLM costs sentences (status PARTIAL, LLM_UNAVAILABLE), never the whole analysis."""

    def __init__(self, budget_s=None):
        self.n_used, self.failed, self.rejected = 0, False, False
        self.masking_failed = False   # customer text could not be masked: that LLM call was skipped
        self.rejected_values = []     # what the last rejected output held that the facts do not (for a retry)
        self.deadline = time.monotonic() + budget_s if budget_s else None

    def limit(self, task):
        """(timeout_s, retries) for the next call, or None to skip it (out of time). No budget: the defaults."""
        if self.deadline is None:
            return ()
        left = self.deadline - time.monotonic()
        if left < MIN_LEFT_S:
            return None
        normal = TASK_TIMEOUT_S.get(task, TIMEOUT_S)
        return (max(1, int(min(normal, left))), 1 if left >= 2 * normal else 0)

    @property
    def used(self):
        return self.n_used > 0


def write(task, instruction, facts, schema, texts_of, outcome):
    """Run one LLM task. Returns the parsed dict, or None (caller keeps its template)."""
    if model_name() is None or outcome.failed:  # after one failure in this analysis, skip the rest
        return None
    limit = outcome.limit(task)
    if limit is None:  # the analysis budget is used up: keep the template
        log.warning("LLM %s skipped: analysis time budget used up", task)
        outcome.failed = True
        return None
    token = _call_limit.set(limit or None)
    try:
        result = generate(task, instruction, facts, schema)
    except privacy.MaskingError as exc:
        log.error("LLM %s skipped, payload not masked: %s", task, exc)
        outcome.failed = outcome.masking_failed = True
        return None
    except Exception as exc:  # outage, timeout, bad output: keep the template
        log.warning("LLM %s failed: %s", task, exc)
        outcome.failed = True
        return None
    finally:
        _call_limit.reset(token)
    texts = texts_of(result)
    bad = [n for text in texts for n in invented_numbers(text, facts)]
    if bad:
        log.warning("LLM %s rejected, numbers not in facts: %s", task, bad)
        outcome.rejected, outcome.rejected_values = True, bad
        return None
    bad = [x for text in texts for x in invented_identifiers(text, facts)]
    if bad:
        log.warning("LLM %s rejected, codes or cause names not in facts: %s", task, bad)
        outcome.rejected, outcome.rejected_values = True, bad
        return None
    outcome.n_used += 1
    return result
