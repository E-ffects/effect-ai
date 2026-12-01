"""Synthetic customer mails with personal data, for the masking check (eval/pii_mail_v1.json).

    python scripts/make_pii_mail_set.py --per-label 8

Each mail wraps a dataset intake text (2026-10~, stratified by intake label) in a realistic Korean customer mail:
greeting, signature, quoted reply, CC line, English names, phone numbers written in different ways.
The fake values (Faker ko_KR) are chosen here and the LLM must copy them verbatim; gold spans are found by string
search, so the LLM never decides what the truth is. Mails that drop a value or change P/N, Lot, D/C or quantities
are discarded. Only dataset texts and fake values are sent to the LLM.
"""
import argparse
import json
import random
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from faker import Faker
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rma_agent.agents import llm  # noqa: E402
from rma_agent.db import connect  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "eval" / "pii_mail_v1.json"
TITLES = ["과장", "대리", "책임", "선임", "차장", "부장", "주임", "매니저", "팀장", "수석", "프로"]
COMPANY_CORE = ["한빛전장", "대성모빌리티", "세진일렉트릭", "미래오토텍", "동아에너지솔루션", "케이원시스템즈", "우진테크",
                "현성전자", "에이치엘파워", "그린배터리", "삼영정밀", "태광오토모티브", "누리반도체", "제일씨앤에스",
                "스마트드라이브", "오성메카트로닉스", "신화전자", "다온모터스", "블루셀에너지", "한결ENG"]
EN_NAMES = ["Kevin Park", "Jenny Kim", "Daniel Lee", "Sophia Choi", "Michael Jung", "Grace Han", "Brian Yoon", "Amy Seo"]
STYLES = [
    "회신 메일: 맨 위에 짧은 답장, 아래에 '-----Original Message-----'와 From/Sent/To/Subject 헤더가 있는 원래 메일 인용",
    "정식 통보 메일: 제목 줄, 수신/참조 줄, 인사, 본문, 여러 줄 서명(직함, 회사, 주소, 전화, 이메일)",
    "짧고 급한 메일: 인사 생략, 본문 뒤에 한 줄 서명('홍길동 드림 / 010-...')",
    "협력사 담당자 여러 명 언급: 본문 중간에 다른 담당자 이름과 연락처를 안내",
    "영문 서명이 섞인 메일: 한국어 본문, 영문 이름과 영문 서명 블록",
    "모바일에서 보낸 메일: 'iPhone에서 보냄' 같은 꼬리말, 번호를 공백으로 띄어 씀",
]


class _Mail(BaseModel):
    mail: str


INSTRUCTION = """아래 '원문'을 본문으로 삼아 실제 협력사 고객이 보낸 것 같은 한국어 불량 통보 메일 한 통을 써라.
- 형식: {style}
- '반드시 넣을 값'의 값을 하나도 빠짐없이, 글자 하나 바꾸지 말고 그대로 넣는다(띄어쓰기·하이픈·괄호 포함).
- 원문에 있는 P/N, Lot, D/C, 수량(pcs), 고객 코드, 증상 서술은 글자 그대로 둔다. 새 숫자나 새 제품 정보를 지어내지 않는다.
- 값 외의 다른 실명, 전화번호, 이메일, 주소는 만들지 않는다.
- mail에 메일 전체 텍스트만 넣는다."""


def fake_values(fk, rnd):
    core = rnd.choice(COMPANY_CORE)
    company = rnd.choice([core, core, f"(주){core}", f"{core}(주)", f"주식회사 {core}", f"{core}㈜"])
    n1, n2 = fk.name(), fk.name()
    mobile = f"010-{rnd.randint(1000, 9999)}-{rnd.randint(1000, 9999)}"
    mobile = rnd.choice([mobile, mobile.replace("-", " "), mobile.replace("-", "."), mobile.replace("-", ""),
                         "+82 " + mobile[1:]])
    office = rnd.choice([f"031-{rnd.randint(200, 999)}-{rnd.randint(1000, 9999)}",
                         f"02-{rnd.randint(200, 9999)}-{rnd.randint(1000, 9999)}",
                         f"(055) {rnd.randint(200, 999)}-{rnd.randint(1000, 9999)}"])
    values = {"PERSON": [n1, n2], "ORG": [company], "PHONE": [mobile, office],
              "EMAIL": [f"{fk.user_name()}@{rnd.choice(['hanbit-auto.co.kr', 'daesung.com', 'mirae-ot.kr', 'gmail.com'])}"],
              "ADDRESS": [fk.address()]}
    if rnd.random() < 0.35:
        values["PERSON"].append(rnd.choice(EN_NAMES))
    return values


PROTECT = re.compile(r"PCB-[A-Z0-9-]+|LT-\d+|D/C \d+|(?<![A-Za-z0-9])[AS]\d{2}(?!\d)|[\d,]+pcs")


def spans_of(mail, values):
    out = []
    for typ, vals in values.items():
        for v in vals:
            start = mail.find(v)
            if start < 0:
                return None
            while start >= 0:
                out.append([start, start + len(v), typ])
                start = mail.find(v, start + len(v))
    return out


def make(row, values, style):
    instruction = INSTRUCTION.format(style=style)
    facts = {"원문": row["raw_text"], "반드시 넣을 값": [v for vals in values.values() for v in vals]}
    mail = llm.generate("mail_synth", instruction, facts, _Mail)["mail"]
    gold = spans_of(mail, values)
    kept = all(t in mail for t in PROTECT.findall(row["raw_text"]))
    if gold is None or not kept:
        return None
    return {"rma_id": row["rma_id"], "intake_label": row["intake_label"], "detection_stage": row["detection_stage"],
            "created_at": row["created_at"], "style": style, "text": mail, "gold": gold,
            "protect": [[m.start(), m.end()] for m in PROTECT.finditer(mail)]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--per-label", type=int, default=8)
    parser.add_argument("--seed", type=int, default=20261201)
    args = parser.parse_args()
    import os
    os.environ["RMA_MASKING"] = "off"   # the prompt carries dataset text + fake values only; keep them verbatim
    if llm.model_name() is None:
        raise SystemExit("LLM is off: set RMA_LLM and the key")
    rnd, fk = random.Random(args.seed), Faker("ko_KR")
    Faker.seed(args.seed)
    conn = connect()
    rows = [dict(r) for r in conn.execute(
        """select r.rma_id, r.raw_text, r.detection_stage, s.intake_label, s.created_at
           from rma_claim r join rma_item i using(rma_id) join symptom_assessment s using(rma_item_id)
           where r.opened_at >= '2026-10-01' order by r.rma_id""")]
    by_label = {}
    for r in rows:
        by_label.setdefault(r["intake_label"], []).append(r)
    picked = [r for label in sorted(by_label) for r in rnd.sample(by_label[label], min(args.per_label, len(by_label[label])))]
    jobs = [(r, fake_values(fk, rnd), STYLES[i % len(STYLES)]) for i, r in enumerate(picked)]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda j: make(*j), jobs))
    kept = [m for m in results if m]
    OUT.write_text(json.dumps({"version": 1, "model": llm.model_name(), "seed": args.seed, "mails": kept},
                              ensure_ascii=False, indent=1))
    print(f"{len(kept)}/{len(jobs)} mails kept -> {OUT}")


if __name__ == "__main__":
    main()
