"""Which lookup does a chat question need: keyword rules (A) vs one LLM call (B), on the same questions.

    python scripts/exp_chat_tools.py [--out results/x.md]

Questions are written the way QA staff ask, several wordings per lookup (including ones without the obvious keyword)
and questions that need no lookup (answered from the analysis result). Score: right lookup picked, time per question.
Then each lookup is run on sample returns to check the facts it brings.
"""
import argparse
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("LANGSMITH_TRACING", "false")
from rma_agent import run_analysis  # noqa: E402
from rma_agent.agents import chat_tools  # noqa: E402
from rma_agent.agents.runtime import get_runtime  # noqa: E402

QUESTIONS = [
    # same lot
    ("같은 Lot에서 다른 반품 또 있어?", "same_lot"),
    ("이 로트로 만든 보드 중에 문제 생긴 거 또 있어?", "same_lot"),
    ("이 Lot 다른 고객한테서도 반품 들어왔어?", "same_lot"),
    ("같은 생산 묶음에서 나온 반품 몇 건이야?", "same_lot"),
    ("LT 번호 같은 건 더 없어?", "same_lot"),
    ("이 Lot은 이번 한 건뿐이야?", "same_lot"),
    ("동일 로트 반품 이력 보여줘", "same_lot"),
    ("이거랑 같이 만들어진 제품도 불량 났어?", "same_lot"),
    # linked lots
    ("같은 설비에서 비슷한 시기에 만든 것도 반품됐어?", "linked_lots"),
    ("OLE-02에서 같이 돌린 Lot들은 괜찮아?", "linked_lots"),
    ("같은 자재 Lot 쓴 다른 Lot에서도 문제 있어?", "linked_lots"),
    ("앞뒤로 생산한 Lot에서도 같은 불량 들어왔어?", "linked_lots"),
    ("이 원인 공정 장비 거친 다른 Lot 반품 있어?", "linked_lots"),
    ("주변 Lot까지 퍼졌는지 봐줘", "linked_lots"),
    ("같은 동박 자재 쓴 제품들 상황은?", "linked_lots"),
    ("인접 로트 반품 현황 알려줘", "linked_lots"),
    # customer
    ("이 고객 최근에 같은 불량 또 보냈어?", "customer"),
    ("A01에서 요즘 이런 반품 자주 와?", "customer"),
    ("이 업체 최근 3개월 반품 몇 건이야?", "customer"),
    ("고객사에서 같은 증상으로 들어온 게 더 있어?", "customer"),
    ("이 고객 이번이 처음이야?", "customer"),
    ("요즘 이 거래처 클레임 많아?", "customer"),
    ("같은 고객이 전에도 이런 걸로 반품했어?", "customer"),
    ("이 회사 최근 반품 이력", "customer"),
    # cause history
    ("이 원인 전에 어떻게 조치했고 효과 있었어?", "cause_history"),
    ("과거 대책 뭐였어?", "cause_history"),
    ("이 원인으로 예전에 대책 세운 적 있어?", "cause_history"),
    ("대책 시행하고 나서도 또 나왔어?", "cause_history"),
    ("그때 조치 효과가 있었어?", "cause_history"),
    ("이 불량 원인 대책 이력 보여줘", "cause_history"),
    ("재발 방지 대책은 언제 했어?", "cause_history"),
    ("SCAR 같은 거 공급사에 요청한 적 있어?", "cause_history"),
    # no lookup (answered from the analysis result)
    ("이 RMA의 원인 후보와 근거를 설명해줘", None),
    ("1순위로 확정하려면 뭐가 더 필요해?", None),
    ("이거 재발이야?", None),
    ("고객한테 뭐라고 회신하면 돼?", None),
    ("처리방안은 뭐로 제안됐어?", None),
    ("왜 L3야?", None),
    ("비슷한 과거 사례 보여줘", None),
    ("요약해줘", None),
]
SAMPLES = ["RMA-08927", "RMA-07838", "RMA-07913", "RMA-09411"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    a = ap.parse_args()
    rows = []
    for q, want in QUESTIONS:
        t0 = time.perf_counter()
        ra = chat_tools.pick_rule(q)
        ta = time.perf_counter() - t0
        t0 = time.perf_counter()
        rb = chat_tools.pick_llm(q)
        tb = time.perf_counter() - t0
        rows.append((q, want, ra, rb, ta, tb))
        print(f"{'O' if ra == want else 'X'} {'O' if rb == want else 'X'} {q} -> A {ra} / B {rb} (want {want})", flush=True)
    n = len(rows)
    acc = lambda k: sum(r[k] == r[1] for r in rows) / n
    groups = {}
    for q, want, ra, rb, *_ in rows:
        g = groups.setdefault(want or "none", [0, 0, 0])
        g[0] += 1
        g[1] += ra == want
        g[2] += rb == want
    lines = ["# 챗봇 조회 도구 선택: 규칙(A) vs LLM(B)", "",
             f"- 질문 {n}개 (도구별 8개, 조회 불필요 8개), LLM {os.environ.get('RMA_LLM', 'openai:gpt-5.4-mini')}", "",
             "| 방식 | 정답률 | 질문당 시간 |", "|---|---:|---:|",
             f"| A 규칙 | **{acc(2):.1%}** | {sum(r[4] for r in rows) / n * 1000:.1f} ms |",
             f"| B LLM | **{acc(3):.1%}** | {sum(r[5] for r in rows) / n:.2f} s |", "",
             "| 필요한 조회 | 질문 | A 정답 | B 정답 |", "|---|---:|---:|---:|"]
    for g, (cnt, ha, hb) in groups.items():
        lines.append(f"| {g} | {cnt} | {ha} | {hb} |")
    lines += ["", "## 틀린 질문", "", "| 질문 | 정답 | A | B |", "|---|---|---|---|"]
    lines += [f"| {q} | {w} | {ra} | {rb} |" for q, w, ra, rb, *_ in rows if ra != w or rb != w]
    rt = get_runtime()
    lines += ["", "## 조회 결과 확인 (샘플 반품, 분석 시점 기준)", ""]
    for rma in SAMPLES:
        out = run_analysis(rma)
        for tool in chat_tools.TOOLS:
            r = chat_tools.run(tool, rt, rma, out["as_of"], out["result"])
            f = r["facts"]
            lines.append(f"- {rma} `{tool}`: {f.get('조회')} · {f.get('건수') or f.get('결과') or f.get('같은 원인 확정 반품')}"
                         + (f" · 최근 {', '.join(i['RMA'] for i in f.get('최근 반품', [])[:3])}" if f.get("최근 반품") else ""))
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
