"""Masking of everything that leaves the server (OpenAI LLM, embeddings, LangSmith).

Outbound gate: every external call masks its whole payload here, not selected fields, so a new field or a new
question path is covered without being listed. llm.generate -> mask_payload(facts), rag.Embedder -> mask_texts,
LangSmith -> scrub_trace. Mail headers and signature blocks are dropped before the other steps.

mask_text(text) replaces personal data and company names with type tokens ([이름], [회사], [주소], [전화], [이메일], ...):
  1. protected domain tokens are kept: P/N, Lot, D/C, customer codes (A08), quantities, identifiers (OLE-02, RMA-08927)
  2. rules: phone, email, business/resident registration numbers, URLs, company names with a legal form ((주), 주식회사)
  3. dictionary: customer names from the customer table
  4. local NER: atonlee/koelectra-ko-pii-ner (Apache-2.0, int8 ONNX, about 15 MB) for names, addresses, other companies
The model runs inside this process; text is never sent anywhere to be masked.
Choice and numbers: results/20261201_pii_masking.md (names 100%, companies 84%, addresses 99%, 0 domain tokens damaged).

safety_net(text) runs rules 2-3 only (no NER, under 1 ms). llm.generate applies it to the whole prompt (instruction
and keys too) as a second check, and logs a warning when it finds any.

Settings:
  RMA_MASKING    on (default): rules + NER. The model files must exist; otherwise MaskingError (fail closed).
                 rules: rules + dictionary only (development and tests without the model files).
                 off: no masking. Experiments only; logged as a warning.
  RMA_PII_MODEL  folder with the model files (default models/pii). Fetch them: python -m rma_agent.privacy fetch

Callers never send the original text when masking fails: they catch MaskingError and use their non-LLM path.
"""
import hashlib
import json
import logging
import os
import re
import sys
import threading
import urllib.request
from pathlib import Path

from .domain_profile import get_profile

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
MODEL_ID = "atonlee/koelectra-ko-pii-ner"
MODEL_REVISION = "1e75c01e707232401883cf364151bbe2e560c708"
# local name -> (path in the model repository, sha256)
MODEL_FILES = {
    "model_int8.onnx": ("onnx/model_int8.onnx", "53cd2da73867d0a66ea2bec70b582d164115803788438bd63fd8a9ed365868e7"),
    "tokenizer.json": ("onnx/tokenizer.json", "9bc85a2412ae3694bffac69cb152a9aafd59fd0357e540a343fa9daa62099c38"),
    "config.json": ("config.json", "65b1c2e17c4eb6d4f5be29e4374784a03c7b886229af948757e55f3b79444a23"),
}
MAX_CHUNK = 400        # characters per NER pass (well under the model's 512 tokens)
NER_BATCH = 32
CACHE_LIMIT = 50_000   # masked texts kept in memory (RAG rebuilds mask only new cases)

TOKEN = {"PERSON": "[이름]", "ORG": "[회사]", "ADDRESS": "[주소]", "PHONE": "[전화]", "EMAIL": "[이메일]",
         "URL": "[URL]", "BIZ_NO": "[사업자번호]", "ID_NO": "[식별번호]"}
# model label -> masked type (tier 1 identifiers become [식별번호]); other labels (DATE, QUANTITY, PLACE, ...) are kept
NER_TYPES = {"NAME": "PERSON", "ORGANIZATION": "ORG", "ADDRESS": "ADDRESS", "ZIPCODE": "ADDRESS", "PHONE": "PHONE",
             "EMAIL": "EMAIL", "URL": "URL", "RRN": "ID_NO", "ALIEN_ID": "ID_NO", "PASSPORT": "ID_NO",
             "DRIVER_LICENSE": "ID_NO", "ACCOUNT_NUMBER": "ID_NO", "CARD_NUMBER": "ID_NO"}

def _build_protect_regex():
    patterns = list(get_profile().get("protected_patterns") or [])
    if not patterns:
        patterns = [
            r"(?<![A-Za-z0-9])LT-\d+",
            r"D/C\s?\d+",
            r"(?<![A-Za-z0-9])[A-Z]\d{2}(?!\d)",
            r"\d[\d,]*\s?(?:pcs|PCS|ea|EA|개)",
            r"(?<![A-Za-z0-9])[A-Z]{2,}[A-Z0-9_]*-[A-Z0-9-]+",
        ]
    return re.compile("|".join(patterns))


def _profile_domain_terms():
    return set(get_profile().get("protected_domain_terms") or ())


# Domain tokens the NER and the company rules must not touch (loaded from active domain profile)
PROTECT = _build_protect_regex()
# Always masked (structured, precise); applied before the protection
RULES = [
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("URL", re.compile(r"https?://\S+|\bwww\.\S+")),
    ("ID_NO", re.compile(r"(?<!\d)\d{6}\s?-\s?[1-8]\d{6}(?!\d)")),                       # resident / alien registration
    ("BIZ_NO", re.compile(r"(?<!\d)\d{3}-\d{2}-\d{5}(?!\d)")),
    ("PHONE", re.compile(r"(?<![\d-])(?:\+82[- .]?\(?0?\)?\s?|0)\d{1,2}[)\- .]\s?\d{3,4}[- .]?\d{4}(?![\d-])")),
    ("PHONE", re.compile(r"(?<!\d)01[016789]\d{7,8}(?!\d)")),
]
# Korean street / lot-number address, from the province or "OO시 OO구" to the building number: the whole span, so the
# city and district names do not survive next to a masked street (the NER alone left "서울[주소]시 테스트[주소]")
_PROVINCE = (r"(?:서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충청[남북]|전라[남북]|경상[남북]|충[남북]|전[남북]|경[남북]|제주)"
             r"(?:특별자치시|특별자치도|특별시|광역시|도|시)?(?![가-힣])")
ADDRESS = re.compile(
    rf"(?:{_PROVINCE}|[가-힣]{{1,6}}시(?=\s+[가-힣]{{1,6}}(?:구|군)\s))"
    r"(?:\s+[가-힣0-9]{1,10}(?:시|군|구|읍|면|동|리))*"
    r"\s+[가-힣0-9·]{1,15}(?:로|길|거리|가|동|읍|면|리)(?:\s?\d+번?길)?\s*(?:지하\s?)?\d+(?:-\d+)?(?:번지)?"
    r"(?:[ ,]+\d+(?:동|층|호))*(?:\s?\([^)\n]{1,20}\))?")
RULES.append(("ADDRESS", ADDRESS))

# ---------- mail structure
_HEADER = re.compile(r"(?im)^([ \t>]*(?:From|To|Cc|Bcc|Sent|보낸 ?사람|받는 ?사람|참조|보낸 ?날짜)[ \t]*:)[ \t]*\S.*$")
_SIGN_OFF = re.compile(r"(?i)^(?:--+|(?:best|kind|warm)?\s*regards,?|sincerely,?|thanks,?|[가-힣 ]{2,12}\s(?:드림|올림))$")
# a line with analysis data or a sentence stays (its contact details are still masked in place)
_CONTENT = re.compile(r"PCB-|LT-\d|RMA-\d|D/C|\d\s?(?:pcs|PCS|ea|EA)|(?:다|요|까|죠)[.?!]?$|[.?!]$|^[ \t>]*(?:Subject|제목)[ \t]*:")


def _is_content(line):
    words = get_profile().get("symptom_words") or ()
    return len(line) > 80 or bool(_CONTENT.search(line)) or "불량" in line or any(w in line for w in words)


def _is_contact(line):
    return any(rx.search(line) for typ, rx in RULES if typ in ("EMAIL", "PHONE", "ADDRESS")) or bool(LEGAL_FORM.search(line))


def strip_mail_blocks(text):
    """Text without mail header values and signature blocks: a run of non-sentence lines holding a phone, e-mail,
    address or company form, or following a sign-off, becomes "[서명]". Names and company names without a legal form
    sit in those blocks and need no recognition there."""
    if not text or "\n" not in text:
        return text
    lines = _HEADER.sub(r"\1 [메일 헤더]", text).split("\n")
    out, run, signed = [], [], False

    def flush():
        nonlocal signed
        if run and (signed or any(_is_contact(l) or _SIGN_OFF.match(l.strip()) for l in run)):
            if not out or out[-1] != "[서명]":
                out.append("[서명]")
        else:
            out.extend(run)
        run.clear()
    for line in lines:
        bare = line.strip()
        if _SIGN_OFF.match(bare):
            run.append(line)
            signed = True
        elif not bare or _is_content(bare) or "[메일 헤더]" in bare:
            flush()
            if bare:
                signed = False
            out.append(line)
        else:
            run.append(line)
    flush()
    return "\n".join(out)
LEGAL_FORM = re.compile(r"(?:주식회사|유한회사|\(주\)|\(유\)|㈜)\s?[가-힣A-Za-z0-9&]+"
                        r"|[가-힣A-Za-z0-9&]+\s?(?:주식회사|유한회사|\(주\)|\(유\)|㈜)")


# Process and symptom words the NER has read as names (loaded from active domain profile).
# Words of the master tables (symptoms, causes, processes, escapes) are added at first use (_domain_terms).
DOMAIN_TERMS = _profile_domain_terms()
JOSA = ("입니다", "이란", "란", "으로", "에서", "에게", "까지", "부터", "이", "가", "은", "는", "을", "를", "의", "에", "도", "로", "와", "과", "만")


class MaskingError(RuntimeError):
    """Masking could not run (model missing or failed). Callers must not send the original text."""


def mode():
    value = os.environ.get("RMA_MASKING", "on").strip().lower()
    return value if value in ("on", "rules", "off") else "on"


def model_dir():
    return Path(os.environ.get("RMA_PII_MODEL") or ROOT / "models" / "pii")


# ---------- customer dictionary
_names, _names_lock = None, threading.Lock()


def set_customer_names(names):
    """Customer names to mask exactly (longest first). None reloads them from the database on next use."""
    global _names
    with _names_lock:
        _names = None if names is None else sorted({n.strip() for n in names if n and len(n.strip()) >= 2},
                                                   key=len, reverse=True)
    clear_cache()


_terms, _terms_lock = None, threading.Lock()


def _domain_terms():
    """System vocabulary, never names: DOMAIN_TERMS, the chat glossary and the words of the master tables (latin words
    in lower case). Without the DB the master tables are left out."""
    global _terms
    with _terms_lock:
        if _terms is None:
            from .agents.chat_rules import ALIASES, GLOSSARY
            words = set(DOMAIN_TERMS)
            for text in (*GLOSSARY, *GLOSSARY.values(), *ALIASES):
                words.update(_words(text))
            try:
                from .agents.runtime import get_runtime
                masters = get_runtime().masters
                for table in ("symptoms", "causes", "processes", "escapes"):
                    for row in masters[table].values():
                        for value in dict(row).values():
                            if isinstance(value, str):
                                words.update(_words(value))
            except Exception as exc:
                log.warning("master words for masking not loaded, built-in list only: %s", exc)
            _terms = frozenset(w.lower() for w in words)
        return _terms


def _words(text):
    return re.findall(r"[가-힣]+|[A-Za-z]+", text)


def _core(word):
    """The word without a trailing particle: "임피던스가" -> "임피던스"."""
    for josa in JOSA:
        if word.endswith(josa) and len(word) - len(josa) >= 2:
            return word[:-len(josa)]
    return word


def _customer_names():
    global _names
    with _names_lock:
        if _names is None:
            try:
                from .agents.runtime import get_runtime
                rows = get_runtime().conn.execute("select customer_name from customer").fetchall()
                _names = sorted({r[0].strip() for r in rows if r[0] and len(r[0].strip()) >= 2}, key=len, reverse=True)
            except Exception as exc:  # the dictionary is an extra layer; rules and NER still run
                log.warning("customer names for masking not loaded: %s", exc)
                _names = []
        return _names


# ---------- NER (ONNX)
class _Ner:
    def __init__(self, folder):
        missing = [n for n in MODEL_FILES if not (folder / n).exists()]
        if missing:
            raise MaskingError(f"PII model files missing in {folder}: {missing} (python -m rma_agent.privacy fetch)")
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
        self.np = np
        labels = json.loads((folder / "config.json").read_text())["id2label"]
        self.labels = {int(k): v for k, v in labels.items()}
        self.tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
        pad = self.tok.token_to_id("[PAD]") or 0
        self.tok.enable_padding(pad_id=pad, pad_token="[PAD]")
        self.tok.enable_truncation(max_length=512)
        if hasattr(ort, "disable_telemetry_events"):
            ort.disable_telemetry_events()
        options = ort.SessionOptions()
        options.intra_op_num_threads = int(os.environ.get("RMA_PII_THREADS", "2"))
        self.session = ort.InferenceSession(str(folder / "model_int8.onnx"), options, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.session.get_inputs()}

    def spans(self, texts):
        """[(start, end, type)] per text. Batches hold texts of similar length (padding is the main cost)."""
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        found = self._spans([texts[i] for i in order])
        out = [None] * len(texts)
        for i, spans in zip(order, found):
            out[i] = spans
        return out

    def _spans(self, texts):
        out = []
        for i in range(0, len(texts), NER_BATCH):
            part = texts[i:i + NER_BATCH]
            encs = self.tok.encode_batch(part)
            ids = self.np.array([e.ids for e in encs], dtype=self.np.int64)
            feed = {"input_ids": ids, "attention_mask": self.np.array([e.attention_mask for e in encs], dtype=self.np.int64)}
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = self.np.zeros_like(ids)
            preds = self.session.run(None, feed)[0].argmax(-1)
            for enc, pred in zip(encs, preds):
                found, cur = [], None
                for label_id, (s, e), mask in zip(pred, enc.offsets, enc.attention_mask):
                    if not mask or s == e:
                        continue
                    bio, _, name = self.labels[int(label_id)].partition("-")
                    typ = NER_TYPES.get(name)
                    if typ is None:
                        cur = None
                        continue
                    if cur and cur[2] == typ and (bio == "I" or s - cur[1] <= 1):
                        cur[1] = e
                    else:
                        cur = [s, e, typ]
                        found.append(cur)
                out.append([tuple(f) for f in found])
        return out


_ner, _ner_lock = None, threading.Lock()


def _get_ner():
    global _ner
    with _ner_lock:
        if _ner is None:
            _ner = _Ner(model_dir())
            log.info("PII model loaded from %s", model_dir())
        return _ner


def _chunks(text):
    """(offset, piece) pieces of at most MAX_CHUNK characters, cut at a line break or space."""
    start = 0
    while start < len(text):
        end = min(len(text), start + MAX_CHUNK)
        if end < len(text):
            cut = max(text.rfind("\n", start, end), text.rfind(" ", start, end))
            end = cut + 1 if cut > start else end
        yield start, text[start:end]
        start = end


# ---------- spans and replacement
def _rule_spans(text):
    return [(m.start(), m.end(), typ) for typ, rx in RULES for m in rx.finditer(text)]


def _dictionary_spans(text):
    out = []
    for name in _customer_names():
        start = text.find(name)
        while start >= 0:
            out.append((start, start + len(name), "ORG"))
            start = text.find(name, start + len(name))
    return out


def _unprotected(spans, text):
    protected = [(m.start(), m.end()) for m in PROTECT.finditer(text)]
    return [s for s in spans if not any(s[0] < e and b < s[1] for b, e in protected)]


def _starts_inside_word(span, text):
    """A company span starting inside a word is not a company ("보증" in "품질보증팀")."""
    s, _, typ = span
    return typ == "ORG" and s > 0 and "가" <= text[s - 1] <= "힣"


def _script(ch):
    """"ko", "en" or "" (not a letter)."""
    return "ko" if "가" <= ch <= "힣" else "en" if ch.isascii() and ch.isalpha() else ""


def _to_word(span, text):
    """Extend a name or company span to the whole word ("한빛" of "한빛전장", "피던스" of "임피던스가", "홍길동" of
    "홍길동님", "ot" of "Lot"): masking a little more is safe, and the whole word can be checked against the domain
    words."""
    s, e, typ = span
    if typ in ("PERSON", "ORG"):
        if _script(text[s]):
            while s > 0 and _script(text[s - 1]) == _script(text[s]):
                s -= 1
        if _script(text[e - 1]):
            while e < len(text) and _script(text[e]) == _script(text[e - 1]):
                e += 1
    return s, e, typ


def _domain_word(span, text):
    """A name/company span made only of domain words, particles aside ("무연", "차동 임피던스가"). Exact match only, so a
    name that merely starts like a word ("이상윤" vs "이상") is still masked."""
    s, e, typ = span
    words = text[s:e].split()
    terms = _domain_terms()
    # every word must be a domain word ("차동 임피던스가"); one unknown word (a name) keeps the span masked
    def known(word):
        parts = [p for p in re.split(r"[^가-힣A-Za-z]+", word) if p]       # "PSR 들뜸·박리", "e-test"
        return bool(parts) and all(p.lower() in terms or _core(p).lower() in terms for p in parts)
    return typ in ("PERSON", "ORG") and bool(words) and all(known(w) for w in words)


def embed_tag():
    """Part of the embedding cache key: vectors made from differently masked text are not reused."""
    return "off" if mode() == "off" else f"{mode()}:{MODEL_REVISION[:8]}:4"


def _repeats(text, spans):
    """Other occurrences of every name or company found once in this text ("(주)누리반도체" also hides a later
    "누리반도체")."""
    words = set()
    for s, e, typ in spans:
        if typ in ("PERSON", "ORG"):
            word = re.sub(r"주식회사|유한회사|\(주\)|\(유\)|㈜", "", text[s:e]).strip()
            if len(word) >= 3 and not _domain_word((0, len(word), typ), word):
                words.add((word, typ))
    return _unprotected([(m.start(), m.end(), typ) for word, typ in words for m in re.finditer(re.escape(word), text)], text)


def _replace(text, spans):
    if not spans:
        return text
    merged = []
    for s, e, typ in sorted(spans, key=lambda x: (x[0], -x[1])):
        if merged and s < merged[-1][1]:            # overlap: keep the first (longest at that start), extend it
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e, typ])
    out, last = [], 0
    for s, e, typ in merged:
        out += [text[last:s], TOKEN[typ]]
        last = e
    return "".join(out + [text[last:]])


_cache, _cache_lock = {}, threading.Lock()


def reset_domain_terms():
    """Read the master words again (after a refresh that reloaded the master tables)."""
    global _terms
    with _terms_lock:
        _terms = None
    clear_cache()


def clear_cache():
    with _cache_lock:
        _cache.clear()


def mask_texts(texts):
    """Masked copies of texts (same order). Raises MaskingError when RMA_MASKING=on and the model cannot run."""
    current = mode()
    if current == "off":
        log.warning("RMA_MASKING=off: customer text is sent unmasked")
        return list(texts)
    keys = [hashlib.sha1(f"{current}:{t}".encode()).hexdigest() if t else None for t in texts]
    with _cache_lock:
        out = [_cache.get(k) if k else t for k, t in zip(keys, texts)]
    todo = [i for i, (k, o) in enumerate(zip(keys, out)) if k and o is None]
    if not todo:
        return out
    texts = list(texts)
    for i in todo:
        texts[i] = strip_mail_blocks(texts[i])
    spans = {i: _rule_spans(texts[i]) + _unprotected(_dictionary_spans(texts[i]) +
                                                      [(m.start(), m.end(), "ORG") for m in LEGAL_FORM.finditer(texts[i])],
                                                      texts[i]) for i in todo}
    if current == "on":
        pieces = [(i, off, piece) for i in todo for off, piece in _chunks(texts[i])]
        try:
            found = _get_ner().spans([p for _, _, p in pieces])
        except MaskingError:
            raise
        except Exception as exc:
            raise MaskingError(f"PII model failed: {exc}") from exc
        for (i, off, _), piece_spans in zip(pieces, found):
            text = texts[i]
            shifted = [(s + off, e + off, t) for s, e, t in piece_spans]
            words = [_to_word(sp, text) for sp in shifted if not _starts_inside_word(sp, text)]
            spans[i] += _unprotected([sp for sp in words if not _domain_word(sp, text)], text)
    with _cache_lock:
        if len(_cache) > CACHE_LIMIT:
            _cache.clear()
        for i in todo:
            out[i] = _cache[keys[i]] = _replace(texts[i], spans[i] + _repeats(texts[i], spans[i]))
    return out


def mask_text(text):
    """Masked copy of one text ("" and None are returned as is)."""
    return mask_texts([text])[0] if text else text


_ENUM = re.compile(r"[A-Z][A-Z0-9_]*")        # codes such as ROOT_CAUSE_PENDING: left as they are
_LETTERS = re.compile(r"[A-Za-z가-힣]")


def _needs_ner(value):
    """False for enum codes and for values without letters (numbers, dates, phone numbers: the rules cover those)."""
    return bool(_LETTERS.search(value)) and not _ENUM.fullmatch(value)


def _rules_only(value):
    return value if _ENUM.fullmatch(value) else safety_net(value)[0]


def mask_payload(value):
    """A copy of a JSON-like value with every string masked (keys are kept; safety_net sees them in the prompt).
    Raises MaskingError: the caller must not send the payload."""
    found = []

    def collect(v):
        if isinstance(v, dict):
            for item in v.values():
                collect(item)
        elif isinstance(v, (list, tuple)):
            for item in v:
                collect(item)
        elif isinstance(v, str) and _needs_ner(v):
            found.append(v)
    collect(value)
    masked = dict(zip(found, mask_texts(found))) if found else {}

    def rebuild(v):
        if isinstance(v, dict):
            return {k: rebuild(item) for k, item in v.items()}
        if isinstance(v, (list, tuple)):
            return [rebuild(item) for item in v]
        if not isinstance(v, str):
            return v
        return masked[v] if v in masked else _rules_only(v)
    return rebuild(value)


def clip(text, n):
    """The first n characters without a cut value at the end: half a phone number or address no longer matches the
    rules, so the text is cut at a space and trailing digits are dropped."""
    if not text or len(text) <= n:
        return text
    head = text[:n]
    cut = max(head.rfind(" "), head.rfind("\n"))
    head = head[:cut] if cut > n // 2 else head
    return re.sub(r"(?:[\s+(]*\d[\d\-. ()]*|\S*@\S*)$", "", head).rstrip()


def safety_net(text):
    """(text with rules + dictionary applied, number of spans found). Never raises; no NER."""
    if not text or mode() == "off":
        return text, 0
    spans = _rule_spans(text) + _unprotected(_dictionary_spans(text), text)
    return _replace(text, spans), len(spans)


# ---------- LangSmith
def _scrub(value):
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if hasattr(value, "_asdict"):          # NamedTuple rows (past cases); before the tuple check to keep field names
        return _scrub(value._asdict())
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    if isinstance(value, str):
        if not _needs_ner(value):
            return _rules_only(value)
        try:
            return mask_text(value)
        except MaskingError:
            return "[생략: 마스킹 불가]"
    if hasattr(value, "__dataclass_fields__"):
        return _scrub({k: getattr(value, k) for k in value.__dataclass_fields__})
    return value


def scrub_trace(data):
    """LangSmith hide_inputs/hide_outputs: every string masked like any other outbound payload."""
    try:
        return _scrub(data or {})
    except Exception as exc:  # never break tracing; drop the payload instead of sending it unmasked
        log.warning("trace scrub failed, payload dropped: %s", exc)
        return {"scrubbed": "failed"}


_trace_installed = False


def install_trace_filter():
    """Route all LangSmith traces through scrub_trace (once per process)."""
    global _trace_installed
    if _trace_installed:
        return
    _trace_installed = True
    try:
        import langsmith
        langsmith.configure(client=langsmith.Client(hide_inputs=scrub_trace, hide_outputs=scrub_trace))
    except Exception as exc:
        log.warning("LangSmith trace filter not installed: %s", exc)


# ---------- status and model download
def status():
    """For /health: masking mode and whether the model is ready."""
    current = mode()
    if current != "on":
        return {"mode": current, "ner": "unused"}
    if _ner is not None:
        return {"mode": current, "ner": "loaded"}
    return {"mode": current, "ner": "ready" if all((model_dir() / n).exists() for n in MODEL_FILES) else "missing"}


def warm_up():
    """Load the model at start-up so the first request does not wait (no-op unless RMA_MASKING=on)."""
    if mode() == "on":
        _get_ner()


def fetch_model(folder=None):
    """Download the pinned model files and check their SHA-256."""
    folder = Path(folder or model_dir())
    folder.mkdir(parents=True, exist_ok=True)
    for name, (path, sha) in MODEL_FILES.items():
        target = folder / name
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == sha:
            continue
        url = f"https://huggingface.co/{MODEL_ID}/resolve/{MODEL_REVISION}/{path}"
        with urllib.request.urlopen(url, timeout=120) as resp:
            data = resp.read()
        got = hashlib.sha256(data).hexdigest()
        if got != sha:
            raise MaskingError(f"{name}: sha256 {got} != {sha}")
        target.write_bytes(data)
        print(f"{name}: {len(data):,} bytes")
    return folder


if __name__ == "__main__":
    if sys.argv[1:] == ["fetch"]:
        print(fetch_model())
    else:
        print("usage: python -m rma_agent.privacy fetch")
