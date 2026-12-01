# 챗봇 조회 도구 선택: 규칙(A) vs LLM(B)

- 질문 40개 (도구별 8개, 조회 불필요 8개), LLM openai:gpt-5.4-mini

| 방식 | 정답률 | 질문당 시간 |
|---|---:|---:|
| A 규칙 | **72.5%** | 0.0 ms |
| B LLM | **100.0%** | 0.99 s |

| 필요한 조회 | 질문 | A 정답 | B 정답 |
|---|---:|---:|---:|
| same_lot | 8 | 6 | 8 |
| linked_lots | 8 | 5 | 8 |
| customer | 8 | 5 | 8 |
| cause_history | 8 | 5 | 8 |
| none | 8 | 8 | 8 |

## 틀린 질문

| 질문 | 정답 | A | B |
|---|---|---|---|
| LT 번호 같은 건 더 없어? | same_lot | None | same_lot |
| 이거랑 같이 만들어진 제품도 불량 났어? | same_lot | None | same_lot |
| OLE-02에서 같이 돌린 Lot들은 괜찮아? | linked_lots | None | linked_lots |
| 앞뒤로 생산한 Lot에서도 같은 불량 들어왔어? | linked_lots | None | linked_lots |
| 같은 동박 자재 쓴 제품들 상황은? | linked_lots | None | linked_lots |
| A01에서 요즘 이런 반품 자주 와? | customer | None | customer |
| 요즘 이 거래처 클레임 많아? | customer | None | customer |
| 이 회사 최근 반품 이력 | customer | None | customer |
| 대책 시행하고 나서도 또 나왔어? | cause_history | None | cause_history |
| 재발 방지 대책은 언제 했어? | cause_history | None | cause_history |
| SCAR 같은 거 공급사에 요청한 적 있어? | cause_history | None | cause_history |

## 조회 결과 확인 (샘플 반품, 분석 시점 기준)

- RMA-08927 `same_lot`: Lot LT-01603의 다른 반품 · 50건 · 최근 RMA-08905, RMA-08894, RMA-08890
- RMA-08927 `linked_lots`: 외층 에칭 잔동 기준 OLE-02 ±2일로 연결된 Lot의 반품 · 35건 · 최근 RMA-08926, RMA-08912, RMA-08895
- RMA-08927 `customer`: 고객 A01의 최근 90일 같은 증상 반품 · 68건 · 최근 RMA-08905, RMA-08894, RMA-08890
- RMA-08927 `cause_history`: 외층 에칭 잔동의 과거 대책과 결과 · 42건
- RMA-07838 `same_lot`: Lot LT-01275의 다른 반품 · 4건 · 최근 RMA-06858, RMA-06413, RMA-06201
- RMA-07838 `linked_lots`: ENIG Ni 부식(블랙패드) 기준 ENIG-01, ENIG-02 ±2일로 연결된 Lot의 반품 · 118건 · 최근 RMA-07756, RMA-07702, RMA-07693
- RMA-07838 `customer`: 고객 S02의 최근 90일 같은 증상 반품 · 10건 · 최근 RMA-07644, RMA-07285, RMA-07242
- RMA-07838 `cause_history`: ENIG Ni 부식(블랙패드)의 과거 대책과 결과 · 372건
- RMA-07913 `same_lot`: Lot LT-01476의 다른 반품 · 4건 · 최근 RMA-07858, RMA-07801, RMA-07757
- RMA-07913 `linked_lots`: PSR 경화 부족 기준 SMR-02 ±2일로 연결된 Lot의 반품 · 99건 · 최근 RMA-07883, RMA-07878, RMA-07863
- RMA-07913 `customer`: 고객 S04의 최근 90일 같은 증상 반품 · 7건 · 최근 RMA-07905, RMA-07858, RMA-07801
- RMA-07913 `cause_history`: PSR 경화 부족의 과거 대책과 결과 · 51건
- RMA-09411 `same_lot`: Lot LT-01616의 다른 반품 · 55건 · 최근 RMA-09405, RMA-09380, RMA-09370
- RMA-09411 `linked_lots`: 동박 표면 처리 불량 기준 같은 자재 Lot로 연결된 Lot의 반품 · 464건 · 최근 RMA-09418, RMA-09415, RMA-09414
- RMA-09411 `customer`: 고객 A03의 최근 90일 같은 증상 반품 · 20건 · 최근 RMA-09405, RMA-09380, RMA-09321
- RMA-09411 `cause_history`: 동박 표면 처리 불량의 과거 대책과 결과 · 95건

## 결론

- **B(LLM 선택) 채택.** 1차(같은 40문항) A 72.5% / B 92.5%. B가 틀린 2문항(재발 방지 대책, SCAR 요청) 때문에 조회 설명에 "재발 방지 조치, 공급사 개선 요청", "LT 번호"를 넣은 뒤 2차 100%. 설명을 같은 문항으로 고쳤으므로 100%는 낙관적인 값이고, 1차 92.5%를 기대 성능으로 본다.
- A는 틀린 11문항이 전부 "조회 안 함"(키워드 없는 표현)이었다. 엉뚱한 조회를 고른 적은 없다. 그래서 LLM이 꺼졌거나 실패하면 A로 대신한다(`chat_tools.pick`).
- 비용: 질문당 LLM 호출 1번(약 1초) 추가. 품질관리자(QUALITY)의 RMA 화면 질문에만. CS는 조회하지 않는다.
- 실제 답변(RMA-08927, gpt-5.4-mini): 같은 Lot 50건(같은 증상 47건), OLE-02 ±2일 연결 35건(같은 증상 15건), 고객 A01 90일 같은 증상 68건, 외층 에칭 잔동 대책 없음/확정 42건. 답변 2.8~4.4초.
