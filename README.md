# effect-ai

E!ffect 팀 RMA 분석 AI Agent의 AI/DATA 저장소다. 에이전트 5개(CS, 오케스트레이터, QA, 제조, 원인분석)를 LangGraph 그래프로 묶었고, LangSmith로 실행을 추적한다. AI 서버(FastAPI, 구태우)는 `rma_agent`의 함수 5개(`classify`, `triage`, `run_analysis`, `similar_cases`, `refresh_cases`)만 호출한다(`docs/api_spec.md` 1-5). **연결 방법은 `docs/integration_guide.md`.**

## 처음 실행하기 (제출본, 이 순서대로)
이 절만 따라 하면 제출한 두 zip으로 테스트, 분석, AI 서버, 배치 작업까지 돌릴 수 있다. 명령은 모두 저장소 루트(`effect-ai/`)에서 실행한다. 아래 명령과 결과는 2026-12-04에 두 zip을 새 폴더에 풀어 새 가상환경에서 그대로 실행해 확인했다(macOS, Python 3.11).

### 0. 필요한 것
| 항목 | 내용 |
|---|---|
| Python | 3.10 ~ 3.12 (확인 3.11, 배포 이미지 3.12) |
| 디스크 | 약 600MB (데이터 256MB, 가상환경 약 300MB) |
| 인터넷 | `pip install` 때만. 개인정보 가림 모델(선택)을 받을 때 Hugging Face 접속 |
| OpenAI API 키 | **없어도 된다.** 없으면 문장(원인 설명·회신 초안·챗봇 답변)만 정해진 템플릿으로 나오고, 분류·원인 순위·근거·재발 판정은 같다 |
| 외부 서비스 | 필요 없음. DB는 파일(SQLite)로 들어 있다. 팀 PostgreSQL·LangSmith는 선택 |

### 1. 압축 풀기
제출 파일은 두 개다.
- `[울산_1반_2조]_effect-ai.zip`: 코드 (커밋된 파일만, 207개)
- `[울산_1반_2조]_effect-ai_data.zip`: 데이터 `pcb_rma_v6.sqlite`와 `README.md`

코드 zip을 풀면 `effect-ai/` 폴더가 생긴다. 데이터 zip은 그 안의 `effect-ai/data/`에 푼다.
```bash
python3 -m zipfile -e "[울산_1반_2조]_effect-ai.zip" .
python3 -m zipfile -e "[울산_1반_2조]_effect-ai_data.zip" effect-ai/data/
cd effect-ai
ls data/        # README.md  pcb_rma_v6.sqlite
```
- Windows는 탐색기에서 "압축 풀기"로 풀고, `pcb_rma_v6.sqlite`를 `effect-ai\data\`로 옮겨도 된다.
- **macOS 기본 `unzip` 명령은 쓰지 않는다.** 한글 파일명(`datagen/docs/`의 2개)에서 오류가 난다. Finder 더블클릭이나 위 `python3 -m zipfile`은 문제없다.
- 데이터 파일을 다른 곳에 두려면 `.env`에 `RMA_DB=경로`를 넣는다.

### 2. 가상환경과 설치 (약 1분)
```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

### 3. 설정 파일 `.env`
```bash
cp .env.example .env               # Windows: copy .env.example .env
```
- **키 없이 빠르게 보기:** `.env`의 `RMA_LLM=openai:gpt-5.4-mini`를 `RMA_LLM=off`로 바꾼다. 분석 1건 약 0.6초.
- **LLM 문장까지 보기:** `OPENAI_API_KEY=`에 키를 넣고 `RMA_LLM`은 그대로 둔다. 분석 1건 약 10초. 이때 4번의 개인정보 가림 모델도 받는다. 모델이 없으면 고객 원문을 외부 LLM에 보내지 않고 템플릿 문장으로 대신한다(안전한 쪽으로 실패).
- **대표 수치와 같은 원인 순위:** `RMA_CAUSE_RANKER=models/cause_ranker_v6.json`을 넣으면 학습된 재정렬 모델을 켠다(대표 수치 원인@1 90.9%가 이 설정). 비우면 규칙 점수만 쓴다.
- 나머지 변수는 비워 둬도 된다. 뜻은 아래 「설정」 절과 `docs/integration_guide.md` 2장에 있다.

### 4. (선택) 개인정보 가림 모델 받기
```bash
python -m rma_agent.privacy fetch  # models/pii 에 약 15MB. 받은 파일은 SHA-256으로 검사한다
```
LLM을 쓸 때만 필요하다. 받으면 고객 원문의 이름·전화·이메일·주소·회사명을 가린 뒤에만 LLM에 보낸다(`results/20261201_pii_masking.md`).

### 5. 테스트 (약 20초)
```bash
python -m pytest -q tests
```
- 결과: `357 passed, 18 skipped`. 건너뛴 18개는 이 환경에 없는 것이 필요한 테스트다: 4번 개인정보 모델(15개), 8번 배치 패키지 scikit-learn(1개), 이전 데이터 v5(1개), pgvector가 있는 PostgreSQL(1개). 4번과 8번 설치까지 하면 `373 passed, 2 skipped`(약 50초).
- 테스트는 LLM을 부르지 않는다(`tests/conftest.py`가 `RMA_LLM=off`로 고정). 키가 없어도 통과한다.

### 6. 파이썬에서 바로 써 보기
```bash
python - <<'EOF'
import json
from rma_agent import classify, triage, run_analysis, similar_cases, chat

# 1) 고객 원문 → 소분류 (FR-01)
print(json.dumps(classify("P/N PCB-ECU6-A1 Lot LT-01603 ICT 검사에서 숏트 불량 109pcs 발생했습니다.",
                          detection_stage="ICT_FUNCTION", part_no="PCB-ECU6-A1"), ensure_ascii=False)[:400])

# 2) 접수 건의 QA 판정안
print(json.dumps(triage("RMA-08927"), ensure_ascii=False)[:300])

# 3) 원인 분석 (5개 에이전트). 전체 응답 예시는 samples/RMA-08927.json
out = run_analysis("RMA-08927")
print(out["status"], [c["cause_code"] for c in out["result"]["cause_candidates"]])

# 4) 유사 사례 (최대 5건)
print([c["rma_id"] for c in similar_cases("RMA-08927")["items"]])

# 5) 챗봇 질문
print(chat({"audience": "QUALITY", "message": "이번 달 반품 몇 건이야?",
            "scope": {"type": "GENERAL"}, "today": "2026-12-03"})["answer"][:300])
EOF
```
- Windows는 `python - <<'EOF'`와 `EOF` 사이의 코드를 `try.py`로 저장하고 `python try.py`로 돌린다.
- 반품 ID는 `RMA-00001` ~ `RMA-10610`이다. 응답 형식은 `docs/api_spec.md` 3장(3-1 분류, 3-3 분석, 3-4 유사 사례, 3-7 판정안, 3-9 챗봇).
- 미리 만든 응답 6건(공정 원인, 자재 원인, 재발 사건, 정보 부족 재질의 등)은 `samples/`에 있다(`samples/README.md`).

### 7. AI 서버 실행 (FastAPI)
```bash
RMA_AUTH=off uvicorn server.app:create_app --factory --port 8080
# Windows PowerShell: $env:RMA_AUTH="off"; uvicorn server.app:create_app --factory --port 8080
```
`RMA_AUTH=off`는 서비스 토큰 검사를 끄는 로컬 전용 설정이다. 운영에서는 Spring이 발급한 토큰만 받는다. 다른 터미널에서:
```bash
curl -s localhost:8080/ai/v1/status          # db: ok, llm: off|ok, rag: lexical → 잠시 뒤 hybrid(키가 있을 때)
curl -s -X POST localhost:8080/ai/v1/classify -H 'Content-Type: application/json' \
  -d '{"raw_text":"ICT 검사에서 숏트 불량이 발생했습니다","reported_part_no":"PCB-ECU6-A1","detection_stage":"ICT_FUNCTION"}'
curl -s -X POST localhost:8080/ai/v1/analyses -H 'Content-Type: application/json' -d '{"rma_id":"RMA-08927"}'
#   → {"analysis_id":"ana-20261204-08927-…","status":"QUEUED",…}. 그 ID로 결과를 받는다(1초쯤 뒤 SUCCEEDED):
curl -s localhost:8080/ai/v1/analyses/ana-20261204-08927-…
curl -s "localhost:8080/ai/v1/claims/RMA-08927/similar?limit=5"
curl -s -X POST localhost:8080/ai/v1/chat -H 'Content-Type: application/json' \
  -d '{"audience":"QUALITY","message":"이번 달 반품 몇 건이야?","scope":{"type":"GENERAL"},"today":"2026-12-03"}'
```
- 챗봇 검색 색인(RAG)은 서버가 시작할 때 만든다(약 3초). 글자 검색은 바로 쓸 수 있고(`/status`의 `rag: lexical`), OpenAI 키가 있으면 벡터를 뒤에서 만들어 `data/rag/`에 저장한다(약 1분, 끝나면 `rag: hybrid`, 다음 시작부터는 저장된 파일을 바로 읽음). 이 색인은 제출 데이터에 넣지 않았다.

브라우저에서 `http://localhost:8080/docs`를 열면 모든 경로를 직접 눌러 볼 수 있다(FastAPI 자동 문서).

| 경로 | 하는 일 |
|---|---|
| `POST /ai/v1/classify` | 고객 원문 → 소분류, 정보 부족이면 재질의 문장 |
| `POST /ai/v1/triage` | 접수 건의 QA 판정안 |
| `POST /ai/v1/analyses`, `GET /ai/v1/analyses/{id}` | 원인 분석 작업 시작·결과 조회(진행 단계 포함) |
| `POST /ai/v1/followups` | QA가 확정한 원인으로 개선안·회신 초안 다시 만들기 |
| `GET /ai/v1/claims/{rma_id}/similar` | 유사 사례 |
| `POST /ai/v1/chat` | 에이전트 패널 질문(챗봇) |
| `POST /ai/v1/cases/refresh` | 새로 승인된 판정을 사례·검색 색인에 반영 |
| `GET /ai/v1/priority/patterns`, `/priority/responses` | 불량 패턴·대응 우선순위 |
| `GET /ai/v1/live`, `/ready`, `/status` | 상태 확인(쿠버네티스 점검용) |

### 8. 배치 작업 (MLOps)
```bash
python -m pip install -r requirements-batch.txt   # scikit-learn. 학습할 때만 필요(서버는 모델 JSON만 읽음)
```
모두 LLM을 부르지 않는다(비용 0). 재학습·관문·분포 변화는 각각 약 3~4분 걸리고 그동안 화면 출력이 없다. 결과는 `--out-dir` 폴더에 `report.md`(사람이 읽는 보고서)와 `summary.json`으로 남는다. 운영에서는 쿠버네티스 CronJob이 같은 명령을 `batch` 이미지(`docker build --target batch .`)로 실행하고 결과를 S3(`mlops/…`)와 MLflow에 올린다. 자세한 내용은 `docs/mlops.md`.

| 작업 | 명령 | 하는 일 |
|---|---|---|
| 월간 재학습 | `python scripts/retrain.py --until 2026-12-01 --out-dir out/retrain` | 원인 재정렬·유사 사례 모델을 다시 학습하고, 직전 한 달 성능이 떨어지지 않을 때만 교체 후보(`REPLACE`)를 낸다. 적용은 담당자 승인 후 `--apply`. 이 명령의 결과: 원인·유사 사례 모두 `KEEP`(약 3분) |
| 회귀 평가 관문 | `python scripts/eval_gate.py --db data/pcb_rma_v6.sqlite --out-dir out/gate` | 코드·모델 변경 전후 적중률을 기준값(`eval/baseline.json`)과 비교해 떨어지면 실패(종료 코드 2). 배포 전 GitHub Actions에서 돈다. 이 명령의 결과: 7개 지표 모두 통과, `PASS`(약 3분) |
| 주간 분포 변화 | `python scripts/drift_report.py --week 2026-11-23 --out-dir out/drift` | 접수 증상·고객사·품번·AI 1순위 원인의 분포 변화(PSI) 보고서. 이 명령의 결과: `ALERT`(11/23 주 쇼트 반품 몰림. 기준값 의견은 `docs/mlops.md` T4, 약 2.5분) |
| 사례·색인 새로고침 | 서버가 `RMA_REFRESH_CHECK_S`(기본 300초)마다 자동 실행 | 새로 승인된 원인 판정을 사례 저장소와 챗봇 색인에 반영 |
| 챗봇 평가 | `python scripts/eval_chat.py --out results/chat_eval.md` | 챗봇 263문항 채점. **OpenAI 키 필요** |
| 원인 정확도 평가 | `python -m rma_agent.evaluate -p B C --start 2026-10-01 --limit 300 --no-save` | 시간 순서대로 접수를 넣어 원인·공정·장비 적중률 계산(아래 「현재 결과」). `--limit`을 빼면 2,537건 전체 |

### 9. 데이터 설명
- `pcb_rma_v6.sqlite`(압축 34MB, 풀면 256MB): 팀이 만든 **PCB 반품(RMA) 합성 데이터**다. 실제 고객 정보는 없다. 제공받은 샘플은 공정 연결과 시간 순서가 맞지 않아 직접 생성했다.
- 기간 2026-01-06 ~ 2026-12-31, 반품 10,610건. 테이블 46개, 뷰 10개: 고객·제품·Lot·공정 실행·설비 이벤트·자재 Lot·검사·출하·반품·원인 판정·시정 조치·재발 검토·손실 등. 컬럼 설명은 `datagen/docs/데이터사전_v4.md`(v6도 구조 같음).
- 재발 사건 5개, 헛신호(원인과 무관한 공정 이상), 실제 같은 고객 문장을 일부러 넣었다(`datagen/docs/PCB_RMA_v5_설계.md`).
- 만드는 방법: `datagen/run_all.sh`가 v5를 만든다(`datagen/README.md`). v6는 v5의 모든 날짜를 1년 뒤로 옮겨 Spring과 같은 2026년 기준으로 맞춘 팀 공식본이다(내용은 v5와 같음).
- SQLite 형식으로 낸 이유: 서비스가 이 파일을 그대로 읽어 DB 서버 없이 돌고, 테이블 46개의 관계(외래 키·뷰)를 한 파일로 유지한다. 팀 PostgreSQL로 옮기는 방법은 `db/postgres/README.md`.
- 팀 PostgreSQL을 쓰면 파일 대신 `.env`에 `RMA_DATABASE_URL`(읽기 전용 계정)과 `RMA_DB_SCHEMA=pcb`를 넣는다. 운영(쿠버네티스)은 이 방식이다. 결과는 SQLite와 같다.
- 데이터 파일, `.env`, API 키는 git에 올리지 않는다(`.gitignore`).
- 평가 정답(`eval/`)은 분석 시점 이후의 정보라서 예측 코드에서 읽지 않는다(`rma_agent/truth.py`, `tests/test_asof.py`).

### 10. 문제 해결
| 증상 | 원인과 해결 |
|---|---|
| `no such table` 또는 데이터 파일을 못 찾음 | `data/pcb_rma_v6.sqlite` 위치 확인. 다른 곳이면 `.env`에 `RMA_DB=경로` |
| `unzip`에서 `write error` | macOS 기본 `unzip`의 한글 파일명 문제. 1번의 `python3 -m zipfile`이나 Finder로 푼다 |
| 응답에 경고 `LLM_UNAVAILABLE`, 상태 `PARTIAL` | LLM 키가 없거나 호출 실패. 문장만 템플릿이고 순위·근거는 그대로다 |
| `/status`의 `masking`이 모델 없음 | 4번 `python -m rma_agent.privacy fetch`. LLM을 안 쓰면 무시해도 된다 |
| 서버 401 | `RMA_AUTH=off`를 빠뜨림(로컬 실행 시) |
| 마스킹 수치가 기록과 다름 | `onnxruntime` 버전에 따라 회사명 재현율이 조금 달라진다(1.21.0: 0.994, 1.32: 0.987). `requirements.txt`의 고정 버전(1.21.0)을 쓴다 |
| `ModuleNotFoundError: sklearn` | 배치 작업은 `requirements-batch.txt`를 더 설치 |

### 11. 문서 안내
| 문서 | 내용 |
|---|---|
| `README.md` (이 파일) | 실행 방법, 구조, 에이전트 흐름, 평가 결과 |
| `docs/api_spec.md` | AI 서버 API 명세(요청·응답 필드 전체) |
| `docs/integration_guide.md` | Spring·FastAPI·LangSmith 연결 방법, 환경 변수 표 |
| `docs/mlops.md` | 재학습·분포 변화·평가 관문, CronJob·S3·MLflow 운영 |
| `data/README.md` | 데이터 파일 버전과 위치 |
| `datagen/README.md`, `datagen/docs/` | 데이터 생성 스크립트, 데이터 사전(`데이터사전_v4.md`), 설계(`PCB_RMA_v5_설계.md`) |
| `db/postgres/README.md` | SQLite → PostgreSQL 적재 |
| `samples/README.md` | 실제 응답 예시 6건 |
| `results/*.md` | 평가 결과 기록(날짜별). 대표 수치는 아래 「현재 결과」. 제출 zip에는 이 문서들이 가리키는 기록 24개만 넣었다(이전 실험 메모·데이터 버전별 변경 내역은 저장소에만 있다, `.gitattributes`) |

**대표 수치 근거:** 원인@1 90.9%·원인@3 98.7%(학습에 안 쓴 2026-10~12월 2,537건, 원인 재정렬 모델 켬. 끄면 원인@1 86.9%) `results/20261203_oos_accuracy.md` · 유사 사례 Hit@5 90%(정답 20건)·93.6%(11월 642건) `results/20261201_similar_weights_v6.md`, `results/20261201_retrain_v6.md` · 챗봇 263문항 중 261 통과 `results/20261203_chat_cs_eval_v6.md`(BUG-14 조치 #58 뒤 다시 돌려 262) · 재발 사건 5/5 탐지 `results/20261130_recurrence_lot_v6_confirmed.md`.

## 구조
| 파일 | 역할 |
|---|---|
| `rma_agent/db.py` | DB 연결 (읽기 전용) |
| `rma_agent/asof.py` | **시점 통제.** `AsOfStore(conn, as_of)`는 `as_of` 이전에 알 수 있던 데이터만 돌려준다 |
| `rma_agent/__init__.py` | **FastAPI가 부르는 함수:** `classify`, `triage`, `run_analysis`, `analysis_as_of`, `similar_cases`, `refresh_cases`, `pattern_priority`, `response_priority`, `run_follow_up`, `chat` |
| `rma_agent/rag.py` · `rma_agent/agents/chat.py` | 에이전트 패널 질문(`POST /ai/v1/chat`): 화면 문맥 + RAG 검색(과거 사례·기준 문서, 임베딩+글자 혼합, 시점·역할 제한). 벡터는 메모리(기본) 또는 `RMA_RAG_STORE=pgvector`로 PostgreSQL `ai_rag.rag_doc`(HNSW, `rma_agent/rag_store.py`, 결과 동일: `results/20261201_rag_pgvector_v6.md`) |
| `server/app.py` | 참고 AI 서버(FastAPI, `/ai/v1`, 서비스 토큰 검증). 실행법은 `docs/integration_guide.md` 3장 |
| `rma_agent/agents/graph.py` | LangGraph 그래프(B안 흐름), 실행 기록·진행률, LangSmith 연결 |
| `rma_agent/agents/cs.py` · `qa.py` · `manufacturing.py` · `cause_analysis.py` | 에이전트별 로직 |
| `rma_agent/agents/classifier.py` | CS 접수 분류: 과거 접수 검색 + LLM(소분류 정의·예시) |
| `rma_agent/agents/runtime.py` | 공유 자원(DB, 사례 저장소, 공정 기준선, 기준 테이블). 한 번만 불러온다 |
| `rma_agent/tools/process.py` · `inspection.py` | 공정 신호(조건 이탈·σ·설비 이벤트), 검사 장비 검출률 |
| `rma_agent/ranker.py` · `models/` | 원인 후보 학습 재정렬(선택). 모델은 계수만 담은 JSON |
| `rma_agent/predictors.py` | 예측기. 기준선 A(글자 유사도), B(같은 소분류의 과거 원인), C(원인분석 에이전트) |
| `rma_agent/truth.py` | 평가용 정답. **예측기에서 import 금지** |
| `rma_agent/evaluate_classify.py` | CS 분류 정확도 평가 (`python3 -m rma_agent.evaluate_classify --llm 114`) |
| `rma_agent/evaluate.py` | 접수 건을 시간 순서대로 넣고 원인·공정·장비 적중률을 계산 |
| `tests/` | 미래 데이터가 새지 않는지(`test_asof.py`), 그래프 출력이 명세대로인지(`test_agents.py`), 샘플이 실제 출력과 같은지(`test_contract.py`), 서버가 Spring 흐름대로 도는지(`test_server.py`) |
| `results/` | 평가 결과 기록 (날짜별 md, json) |

## 규칙
1. **에이전트와 도구는 `AsOfStore`로만 데이터를 읽는다.** DB에 직접 쿼리하지 않는다.
2. 분석 시점(`as_of`)은 `analysis_start(conn, rma_id)`: QA 접수 판정이 끝나고 접수 소분류가 나온 시각이다.
3. 각 데이터가 "알려진" 시각의 기준은 `asof.py` 맨 위 설명을 따른다. 설비 이벤트는 발생 시각이 아니라 **기록 시각** 기준이다.
4. 과거 사례는 **원인 판정 승인 + 반품별 적용**이 모두 끝난 것만 쓴다.

## 개발용 명령
```bash
python3 -m pytest -q tests
```
코드 프리징 제출용 압축(커밋된 코드만, `.env`·데이터·캐시 제외, 테스트 후 생성):
```bash
scripts/make_submission.sh "dist/[울산_1반_2조]_effect-ai.zip"   # 데이터 zip도 같은 폴더에 만든다
```
```python
from rma_agent import run_analysis
out = run_analysis("RMA-08927")   # as_of 생략 시 분석 시작 시각. 반환 형식은 docs/api_spec.md 3-3
```
```bash
python3 -m rma_agent.evaluate -p A B
```
```bash
python3 -m rma_agent.evaluate -p B --start 2026-07-01 --limit 300 --no-save
```

## 에이전트 흐름 (B안)
```
orchestrator ─┬─ QA: 분석 수준 ────┐
              └─ 제조: Lot 추적 ───┴─▶ 원인분석 ─▶ QA: 근거 검토 ─┬─────────────────────────▶ 제조: 개선안 ─▶ CS: 회신 초안
                                         ▲                 │ 1순위 근거 부족 (1회)
                                         └─ 원인분석: 재정렬 ◀─ 제조: 인접 Lot 같은 증상 반품 조사
```
- **QA 재검토 루프:** QA가 1순위 근거 부족을 지적하면 제조가 후보별로 같은 설비(±2일)·같은 자재 Lot을 쓴 다른 Lot의 같은 증상 반품을 세고, 원인분석이 다시 매긴 뒤 QA가 재검토한다. 원인@1 78.2% → 83.3%, 학습 재정렬과 함께면 89.4% (`results/20261127_qa_recheck_v6.md`, `python3 -m rma_agent.evaluate -p C D`).
- 순위는 점수식, 근거 검토는 규칙(`qa_causal_requirement`)이다. **LLM은 문장만** 쓴다: 원인 설명(원인분석), 검토 의견(QA), 개선안(제조), 고객 회신(CS).
- LLM에는 도구 결과(사실 JSON)만 주고, 출력에 사실에 없는 숫자가 있으면 버리고 템플릿 문장을 쓴다(`LLM_OUTPUT_REJECTED`).
- LLM이 꺼져 있거나 키가 없으면 템플릿 문장으로 동작한다. 호출이 실패하면 상태가 `PARTIAL`, 경고가 `LLM_UNAVAILABLE`이고 순위·근거는 그대로다.
- 원인 점수 = 0.40 × 같은 소분류 투표 + 0.35 × 같은 제품 최근 60일 사례 + 0.25 × 이 Lot의 공정·자재 신호.
- 학습 재정렬(선택, 기본 꺼짐): `RMA_CAUSE_RANKER=models/cause_ranker_v6.json`이면 위 점수의 상위 3개 순서를 로지스틱 회귀(`rma_agent/ranker.py`)가 다시 정한다. 2026-10월 이후 원인@1 78.2% → 85.0%, 장비@1 89.7% → 97.9%, 원인@3 그대로(`results/20261120_cause_ranker_agent_v5.md`). 지금 모델은 `cause-lr-2026-12-01`(3~11월 학습): 월별 재학습 `python scripts/retrain.py`로 11월을 보지 않은 후보가 기존 모델(9/1까지 학습)보다 원인@1 86.7% → 87.5%, 원인@3 97.1% 그대로여서 교체(`results/20261201_retrain_v6.md`). 재학습은 직전 한 달로 비교해 0.5%p 넘게 떨어지는 지표가 없을 때만 교체 후보를 만들고, 담당자 승인 후 `--apply`. 설정한 모델 파일을 읽지 못하면(경로 오류 등) 분석을 멈추지 않고 규칙 순서로 계속하며, 경고 `CAUSE_RANKER_UNAVAILABLE`과 `/health`의 `cause_ranker`로 알린다.
- 장비는 이 Lot이 실제로 지난 장비 중 신호가 가장 강한 것이다. 같은 공정을 여러 장비로 나눠 지났으면 나머지는 `other_equipment`에 둔다.

## 설정
`.env.example`을 `.env`로 복사해 채운다(`.env`는 커밋되지 않는다).
- `RMA_LLM`: `provider:model`. 기본 `openai:gpt-5.4-mini`, `off`면 템플릿만 쓴다. 사용 금지 모델(gpt-6-astra, gpt-6.1-sol, gpt-6-sol, gpt-5.5-pro)은 설정해도 쓰지 않는다(`llm.BLOCKED_MODELS`).
- 모델 비교(RMA-08743, 2026-11-18): gpt-4.1-mini는 근거 판정을 틀리게 옮겨 제외, gpt-5.4-mini(약 10초)와 gpt-5.5(약 13초)는 정확. 시연 때 문장 품질을 더 원하면 `openai:gpt-5.5`. Gemini는 `google_genai:모델명`(패키지 `langchain-google-genai`, 키 `GOOGLE_API_KEY`).
- `OPENAI_API_KEY`: OpenAI 키. 테스트는 LLM을 부르지 않는다(`tests/conftest.py`에서 `RMA_LLM=off`).
- `RMA_LOG_LEVEL`: 서버 로그 수준. 기본 `INFO`(`DEBUG`, `WARNING`, `ERROR`). 형식은 `2026-12-02T18:58:35.918+09:00 INFO [요청 ID] [모듈] 내용`으로 Spring 로그와 같은 시각(한국 시간)·모양. 외부 호출마다 한 줄씩 남기는 httpx·openai·langsmith 로그는 `WARNING` 이상만 남긴다.
- `RMA_LOG_FORMAT`: `text`(기본) 또는 `json`. `json`이면 한 줄에 JSON 하나로, Spring 운영 로그와 같은 필드(`@timestamp`, `log.level`, `log.logger`, `message`, `request_id`, `service.name`, 예외는 `error.*`)를 쓴다. 클러스터는 `json`.
- 요청 ID: Spring이 보낸 `X-Request-ID`를 그 요청의 모든 로그(분석 작업 스레드 포함)에 붙이고 응답 헤더로 돌려준다. 없거나 형식이 맞지 않으면 새로 만든다. 접속 로그는 `POST /ai/v1/analyses 202 35ms`처럼 경로·상태·걸린 시간을 남기고, 성공한 상태 확인(`/live`, `/ready`, `/status`, `/health`)은 남기지 않는다.

## LangSmith
`LANGSMITH_API_KEY`(필수), `LANGSMITH_PROJECT`(선택)를 환경 변수로 넣으면 추적이 켜진다. 그래프와 도구 호출이 한 트레이스로 남고, 응답의 `langsmith_run_id`가 그 ID다. 키가 없으면 추적 없이 그대로 실행된다.

## 예측기 추가하는 법
`predictors.py`에 `predict(store, claim) -> Prediction`을 가진 클래스를 만들고 `PREDICTORS`에 등록한다.
- `Prediction.causes / processes / equipment`: 순위가 매겨진 후보 목록
- 공정 후보에서 자재 원인은 `MATERIAL`, 판정 불가 원인은 `NONE`으로 쓴다.

## 평가 범위
**알려진 원인만 평가한다.** 분석 시작 시각 이전에 같은 원인이 이미 승인된 반품만 점수를 매기고, 처음 보는 원인의 반품은 범위 밖이라 제외한다.

## 현재 결과 (2026-11-19 v5, 2026-11-27 v6에서 같은 값 확인, 2026-10-01 이후 접수 중 알려진 원인 2,537건)
| 예측기 | 원인@1 | 원인@3 | 공정@1 | 공정@3 | 장비@1 | 장비@3 |
|---|---:|---:|---:|---:|---:|---:|
| A 글자 유사도 | 56.0% | 76.4% | 58.5% | 78.8% | 52.3% | 67.6% |
| B 같은 소분류의 과거 원인 | 52.7% | 91.2% | 56.8% | 93.6% | 51.3% | 76.7% |
| **C 원인분석 에이전트** | **78.2%** | **97.8%** | **80.3%** | **98.5%** | **89.7%** | **99.7%** |

- v5는 재발 사건, 헛신호, 실제 같은 고객 문장을 넣어 v4보다 어렵다. 같은 에이전트가 v4에서는 원인@1 85.5%, 원인@3 97.5%였다(`results/20261118-1303_A-B-C.md`). 원인@3은 v5에서도 그대로다.
- 같은 사건 후속(1,920건) 원인@1 82.9%, **다른 사건 같은 원인(617건) 63.5%**. 처음 겪는 사건에 대한 실력은 뒤쪽에 가깝다.
- 재발 사건별 원인@1: P04R 90.6%, P05R 78.7%, P12R 70.0%, P09R(자재, 신호 없음) 12.5%. 헛신호가 걸친 Lot은 80.2%로 끌려가지 않았다.
- 사건성 원인(과거 사례가 특정 장비·자재 Lot을 가리킴)인데 이 Lot에 신호도, 같은 장비·자재도 없으면 점수를 깎는다(0.8, 같은 장비만 지났으면 0.5). 값은 2026-07~09에서 고르고 2026-10 이후에 그대로 적용했다. 다른 사건 원인@1이 54.7% → 69.0%로 올랐다.
- 약한 곳: 불량 미재현(ELEC04·DIM01, 분석 시작 시점엔 반송품 시험 결과가 없음), 오픈(ELEC01, 취급 스크래치와 재검 오처리처럼 단발 원인끼리 구분이 어려움), 정보 부족(INSUFFICIENT_INFO). 자세한 결과는 `results/`를 본다.

## 에이전트 협업과 추가 판단 (v6, 2026-11-27 ~ 12-01)
| 기능 | 내용 | 결과 |
|---|---|---|
| **QA 재검토 루프** | QA가 1순위 근거 부족을 지적하면 제조가 인접 Lot(같은 설비 ±2일·같은 자재 Lot)의 같은 증상 반품을 조사하고, 원인분석이 다시 매긴 뒤 QA가 재검토(1회). 기록은 5번 단계의 `substeps` | 원인@1 78.2% → **83.3%**, 장비@1 89.7% → 93.6% (`results/20261127_qa_recheck_v6.md`) |
| **기존 불량 추가 반품** (`result.existing_issue`) | 같은 Lot·원인 공정의 같은 설비 ±2일·같은 자재 Lot에서 QA가 이미 원인을 판정한 반품이 있고, 그 원인이 후보 3순위 안이면 제안하고 1순위로 올림 | 정밀도 95.9%(같은 Lot 98.7%, 같은 설비 55.4%), 같은 Lot 재현율 99.0% (`results/20261130_existing_issue_v6.md`) |
| **유사 사례 종합 유사도** (`rma_agent/similar_rank.py`) | 화면의 `similarity`와 순서를 한 숫자로: `0.8 × Dice(문장) + 0.2 × 같은 원인 확률`(로지스틱 회귀: 문장 유사도·같은 Lot·지난 설비·제품·고객·경과일). 끄기 `RMA_SIMILAR_MODEL=off`(Dice만) | 5~12월(매달 재학습) Hit@1 74.3% → **83.6%**, Hit@5 94.2% → 95.6%. 정답셋 20건 Hit@1 11 → 13. 유사 사례 80%가 0.7 이상 (`results/20261201_similar_weights_v6.md`) |
| **상태별 모순 방지** | Lot을 모르면 재고 보류 대신 Lot 정보를 요청, 증상이 미확정이면 재발 제안 없음 | 테스트로 고정 |

## 재발 판정과 후보 Lot (2026-11-19, v5)
- **같은 Lot의 반품은 한 사건 (2026-11-30):** 재발 판정에 `same_lot_followup`을 더했다. 같은 Lot의 이전 반품이 분석 시점까지 재발로 확정됐을 때만 true(후속 반품)라서, 후속을 알림에서 빼도 그 Lot의 재발 알림이 빠지지 않는다 (`results/20261130_recurrence_lot_v6_confirmed.md`). 정답 재발 반품 755건은 Lot 72개·사건 5개다. 사건 5/5, Lot 72.2%, 반품 82.0%를 찾는다. Lot 단위 정밀도 47.8% (`results/20261130_recurrence_lot_v6.md`).
- **재발 판정** (`result.recurrence_check`, QA 5단계): 1순위 원인에 시행된 발생 원인 조치와 Lot 생산 시점을 비교해 `RECURRENCE`, `PRE_ACTION_PRODUCT`, `PENDING_CAUSE_REVIEW`, `NOT_APPLICABLE` 중 하나를 낸다. 정답 `recurrence_review` 2,606건과 일치 90.1%, 재발 재현율 82.0%, 검토 대상이 아닌 반품까지 포함한 재발 정밀도 73.2%(분석 시점에 원인이 알려진 반품만 보면 81.1%) (`scripts/eval_recurrence.py`, `results/20261119_recurrence_v5.md`). 원인분석이 틀리면 재발 판정도 틀리므로, 1순위 원인이 이 Lot에 미친 근거(원인 공정의 조건 이탈, 조치하지 않은 설비의 이상, 자재)가 없으면 `PENDING_CAUSE_REVIEW`로 보낸다. 규칙은 2026-07~09에서 고르고 10월 이후로 확인했다.
- **후보 Lot** (`result.candidate_lots`, 제조 6단계): 반품 Lot과 같은 생산 설비를 앞뒤 24시간 안에 썼거나 같은 자재 Lot을 쓴 다른 Lot, 공통점, 출하 여부, 반품 수. 적중률은 재지 않는다.

## CS 분류 결과 (2026-11-18, 2026-10-01 이후 접수 2,953건, 정답은 접수 시 CS 소분류)
| 방식 | 정확도 | 정보 부족 판정 정밀도 / 재현율 |
|---|---:|---:|
| 과거 접수 검색만 (LLM 없음, 전체) | 95.2% | 43.4% / 93.2% |
| **검색 + LLM gpt-5.4-mini** (소분류별 6건 표본 114건) | **100.0%** | 100% / 100% |

- 검색만 쓰면 처음 보는 표현(MARK01 라벨 불일치, SOLD03 패드 들뜸)을 정보 부족으로 잘못 판정해 불필요한 재질의가 생긴다. LLM이 소분류 정의를 읽고 바로잡는다.
- 접수 문장이 정형화된 합성 데이터라 실제보다 쉽다. LLM 표본은 114건이다.
