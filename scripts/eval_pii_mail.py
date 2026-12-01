"""Masking on synthetic customer mails (eval/pii_mail_v1.json, scripts/make_pii_mail_set.py).

    RMA_LLM=openai:gpt-5.4-mini python scripts/eval_pii_mail.py          # masking + classification
    python scripts/eval_pii_mail.py --no-llm                              # masking only

1. Masking: share of each kind of fake value no longer in the masked text, domain tokens lost, and any email or
   phone pattern left in the masked text (values the generator invented are not in the gold list).
2. Classification with the LLM: the mail classified with masking on and off, against the intake label
   (each as of its own labelling time, its own case excluded from the examples).
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
SET = Path(__file__).resolve().parents[1] / "eval" / "pii_mail_v1.json"
LEFT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|(?<![\d-])(?:\+82[- .]?|0)1[016789][- .]?\d{3,4}[- .]?\d{4}(?![\d-])")


def masking(mails):
    from rma_agent import privacy
    privacy.set_customer_names([])
    started = time.perf_counter()
    masked = privacy.mask_texts([m["text"] for m in mails])
    ms = (time.perf_counter() - started) * 1000 / len(mails)
    total, caught, lost, left, misses = Counter(), Counter(), 0, [], []
    for m, out in zip(mails, masked):
        for s, e, typ in m["gold"]:
            total[typ] += 1
            if m["text"][s:e] in out:
                misses.append(f"{typ}: {m['text'][s:e]}")
            else:
                caught[typ] += 1
        lost += sum(m["text"][s:e] not in out for s, e in m["protect"])
        left += LEFT.findall(out)
    return {"recall": {k: round(caught[k] / v, 3) for k, v in sorted(total.items())},
            "protected_lost": f"{lost}/{sum(len(m['protect']) for m in mails)}", "left_contacts": left[:10],
            "ms_per_mail": round(ms, 1), "misses": Counter(misses).most_common(15)}


def classification(mails):
    from rma_agent import privacy
    from rma_agent.agents.classifier import get_classifier
    model = get_classifier()

    def run(mode):
        os.environ["RMA_MASKING"] = mode
        privacy.clear_cache()

        def one(m):
            out = model.classify(m["text"], m["detection_stage"], as_of=m["created_at"], exclude=m["rma_id"])
            return out["minor_code"] or out["status"], out["warnings"]
        with ThreadPoolExecutor(6) as pool:
            return list(pool.map(one, mails))
    result = {}
    for mode in ("off", "on"):
        preds = run(mode)
        result[mode] = {"accuracy": round(sum(p == m["intake_label"] for (p, _), m in zip(preds, mails)) / len(mails), 3),
                        "llm_failed": sum("LLM_UNAVAILABLE" in w for _, w in preds),
                        "masking_failed": sum("MASKING_UNAVAILABLE" in w for _, w in preds),
                        "preds": [p for p, _ in preds]}
    result["changed"] = sum(a != b for a, b in zip(result["off"].pop("preds"), result["on"].pop("preds")))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-llm", action="store_true")
    args = parser.parse_args()
    mails = json.loads(SET.read_text())["mails"]
    os.environ["RMA_MASKING"] = "on"
    print(f"{len(mails)} mails")
    print("masking:", json.dumps(masking(mails), ensure_ascii=False, indent=1))
    if not args.no_llm:
        print("classification:", json.dumps(classification(mails), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
