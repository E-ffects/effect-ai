# MLOps 배치 작업 (AI 담당 몫) — 2026-12-02, 12-03 갱신

인프라 요청 `MLOps AI 작업 명세`(12/2)에 대한 AI 쪽 구현과 답이다. **AI는 실행 가능한 스크립트와 입출력 규약을, 인프라는 클러스터·CI 실행을 맡는다.** 백엔드 작업(피드백 뷰·품질 지표·LangSmith 피드백 전송)은 범위 밖이고, 백엔드가 맞출 규약만 6장에 적는다.

## 1. 공통 규약 (구현: `scripts/mlops_common.py`)

| 항목 | 내용 |
|---|---|
| 실행 | 저장소 루트에서 `python scripts/<name>.py`. 설정은 인자와 환경변수만, 대화형 입력 없음 |
| DB | `RMA_DATABASE_URL`(읽기 전용). `--db <sqlite>`를 주면 그 파일. 쓰기 없음 |
| LLM | 모든 배치가 LLM을 끄고 돈다(`RMA_LLM=off` 고정). 비용 0 |
| 출력 | `--out-dir`(기본 `results/<작업>_<날짜>/`)에 `report.md` + `summary.json` (+ 작업별 파일) |
| 종료 코드 | 0 정상(재학습 REPLACE·KEEP, 분포 OK·WATCH·ALERT, 관문 PASS) / 1 실행 오류 / 2 관문 FAIL |
| 개인정보 | 산출물은 RMA ID·코드값·건수만. 고객 원문·고객사명 없음 |
| 코드 버전 | `summary.json.code_version` = 환경변수 `GIT_SHA`(이미지 빌드 인자) 또는 git HEAD |

`summary.json` 공통 필드: `task`, `started_at`, `finished_at`, `data_until`, `code_version`, `verdict`, `exit_code`, `metrics`, `artifacts`, `resources`(`elapsed_s`, `max_rss_mb`), 오류 시 `error`.

## 2. 작업별 사용법과 측정값

측정: 2026-12-02, 노트북(Apple M 시리즈), SQLite 스냅숏 `pcb_rma_v6.sqlite`. RDS·CPU 1개에서는 느려질 수 있어 **첫 실행 때 `summary.json.resources`를 다시 확인**한다.

| 작업 | 명령 | verdict | 소요 | 최대 메모리 |
|---|---|---|---:|---:|
| T2 재학습 | `python scripts/retrain.py --until 2026-12-01 --out-dir /out` | `REPLACE` / `KEEP` | 188초 | 534 MB |
| T3 회귀 평가 관문 | `python scripts/eval_gate.py --db <스냅숏> --out-dir /out` | `PASS` / `FAIL`(종료 2) | 209초 (CI 첫 실행 416초) | 851 MB |
| T4 분포 변화 | `python scripts/drift_report.py --week 2026-11-23 --out-dir /out` | `OK` / `WATCH` / `ALERT` | 171초 | 442 MB |

모두 목표(CPU 1, 2Gi, 30분) 안이다. Job 설정 제안: `requests: cpu 1, memory 1Gi`, `limits: memory 2Gi`, `activeDeadlineSeconds: 1800`.

### T1. 배치 이미지
- **(가) 선택**: `Dockerfile`에 `batch` 타깃을 추가했다. `docker build .`(타깃 없음)은 마지막 단계인 `server`라서 **지금 배포 이미지는 그대로**다.
- 배치 이미지: `docker build --target batch --build-arg GIT_SHA=$GITHUB_SHA -t <ecr>/effect-ai-batch:<sha> .`
- 배치 전용 의존성은 `requirements-batch.txt`(scikit-learn). 서버는 모델을 JSON으로 읽어 필요 없다.
- `.dockerignore`에서 `scripts`, `eval`을 뺐다(서버 단계는 복사하지 않음).
- 사용자 10001로 돈다. `--out-dir`는 쓰기 가능한 볼륨(emptyDir 등)을 마운트한 경로로 준다.

### T2. 재학습
- 산출물: `report.md`, `summary.json`, `cause_ranker_<until>.json`, `similar_<until>.json`.
- `summary.json.verdict`: 두 모델 중 하나라도 REPLACE면 `REPLACE`. 모델별 판정·수치는 `metrics.cause`, `metrics.similar` (`current`/`candidate`의 cause@1·@3, hit@1·@5, `verdict`, `reason`, `final_model`, `file`).
- **판정 기준 (12/3 변경)**: 모델마다 세 가지로 나눈다. 허용폭은 둘 다 0.5%p(약 1,000건의 달별 오차).

| `verdict` | `reason` | 조건 |
|---|---|---|
| `REPLACE` | `better` | 1순위 지표(원인@1·Hit@1)가 0.5%p 이상 오르고, 어느 지표도 0.5%p 넘게 떨어지지 않음 |
| `KEEP` | `same` | 오차 범위(0.5%p 미만 변화). 바꿔도 얻는 것 없이 QA 화면의 순위만 바뀐다 |
| `KEEP` | `worse` | 어느 지표든 0.5%p 넘게 떨어짐 |

  - 바꾼 이유: 이전 기준(나빠지지만 않으면 REPLACE)에서는 12/3 시험(원인@1 88.7% → 88.8%, +0.1%p)도 REPLACE가 나와 `challenger`가 붙었다. 사람의 교체 판단 기준(0.5%p 이상 개선)과 맞지 않아 코드 판정을 그 기준에 맞췄다. `verdict` 값(REPLACE/KEEP)은 그대로라 MLflow 기록 형식은 바뀌지 않는다.
- 비교 대상인 "지금 모델"은 configmap의 `RMA_CAUSE_RANKER`·`RMA_SIMILAR_MODEL`이 가리키는 파일이다(없으면 기본 파일).
- `--apply`는 로컬 전용이다. 클러스터에서는 쓰지 않는다.
- **승격**: REPLACE면 사람이 리포트(MLflow 실행의 `report.md`)를 보고 모델 파일을 `models/`에 추가하고 configmap 경로를 바꾸는 PR을 올린다. 롤백은 configmap을 이전 파일로 되돌린다. 이전 모델 파일은 지우지 않는다.

### T3. 회귀 평가 관문
- 기준값: `eval/baseline.json` (구간 2026-10-01 ~ 2026-12-01, 원인 모델 `cause-lr-2026-12-01`). 바꿀 때는 `--write-baseline`으로 다시 재서 PR로 올린다(허용폭은 유지).

| 지표 | 기준 | 허용폭 | 대상 |
|---|---:|---:|---|
| `cause@1` | 0.912 | 0.01 | 실제 그래프(`run_analysis`), 원인이 알려진 반품 1,466건 |
| `cause@3` | 0.987 | 0.005 | 같은 1,466건 |
| `recurrence_match` | 0.9482 | 0.02 | 재발 판정 = `recurrence_review`, 618건 |
| `classify_accuracy` | 0.9332 | 0.01 | CS 분류(검색만, LLM 없음), 2,245건 |
| `pii_min_recall` | 0.968 | 0.005 | 마스킹, 가장 약한 종류의 재현율(합성 메일 128건) |
| `pii_protected_lost` | 0 | 0 | 마스킹이 지운 도메인 용어 수(늘면 실패) |
| `pii_left_contacts` | 0 | 0 | 마스킹 뒤 남은 이메일·전화번호 수(늘면 실패) |

- **데이터: 고정 스냅숏**으로 돈다. CI에서 RDS(VPC 안)에 붙기 어렵고, 기준값이 데이터 변화에 흔들리지 않아야 해서다. 스냅숏 `pcb_rma_v6.sqlite`(256 MB)를 S3 `s3://skala-us-finalproj-u1-2/mlops/eval_snapshot/pcb_rma_v6.sqlite`에 올려 두고 CI가 내려받는다. 데이터셋 파일은 저장소에 넣지 않는다(.gitignore).
- 마스킹 모델이 필요하다: CI에서 `python -m rma_agent.privacy fetch`(고정 리비전, 해시 검사) 먼저.
- 완료 조건 확인: 원래 기준값 → `PASS`, 종료 0. `cause@1` 기준을 0.95로 올린 파일 → `FAIL`, 종료 2.
- 주의: 운영 원인 모델이 이 구간 일부를 학습했다. 이 수치는 **버전 간 비교용**이지 정확도 주장이 아니다(정확도는 `results/`의 안 본 기간 평가).

`deploy.yml` 단계 예시 (인프라가 이미지 빌드 앞에 넣음):
```yaml
- uses: actions/setup-python@v5
  with: {python-version: "3.12"}
- run: pip install -r requirements.txt -r requirements-batch.txt && python -m rma_agent.privacy fetch
- run: aws s3 cp s3://skala-us-finalproj-u1-2/mlops/eval_snapshot/pcb_rma_v6.sqlite data/eval_snapshot.sqlite
- run: python scripts/eval_gate.py --db data/eval_snapshot.sqlite --out-dir gate_out   # 종료 2면 배포 중단
```
종료 1(스냅숏·모델을 못 받음 등)도 단계 실패가 된다. 막을지 경고만 할지는 인프라가 정한다.

### T4. 분포 변화 주간 리포트
- 항목: 접수 증상, 고객사 ID, 품번, 분류기 확신도 구간, AI 1순위 원인. 지표: PSI와 새 값 비율(증상·고객사·품번).
- 학습 기간은 운영 원인 모델의 `trained_on`(지금 2026-03-01 ~ 2026-12-01). 확신도·AI 1순위는 학습 기간에서 1,500건 표본(고정 시드).
- **기준값에 대한 의견**: 요청서 기준(PSI 0.1 WATCH, 0.2 ALERT)으로는 **2026-09 ~ 12월 16주가 전부 ALERT**였다. 반품이 사건 단위로 주마다 몰려서(예: 11/23 주 쇼트 4.7% → 24.7%) 한 주 분포가 9개월 평균과 늘 다르다. 주별 증상 PSI 0.56 ~ 2.82, 고객사 0.21 ~ 1.20, 품번 0.03 ~ 0.56. 기준값은 인자(`--watch`, `--alert`)로 바꿀 수 있다.
  - 제안: 시연까지는 알림 없이 리포트만 올리고, 운영 데이터가 몇 주 쌓이면 항목별 평소 주간 변동(예: 과거 주들의 95번째 백분위)으로 기준을 다시 정한다.
  - 사건 몰림과 진짜 변화(새 증상·새 고객사·확신도 하락)를 구분하려면 `new_value_rate`와 `confidence` PSI를 먼저 본다. 11/23 주는 새 값 0%, 확신도 PSI 0.012로, 사건 몰림이지 분포 변화가 아니다.

## 3. 분석마다 남기는 버전·추적 정보 (2026-12-02 추가)
- `model_versions.similar_model`: 유사 사례 모델 이름. 품질 지표를 모델 버전별로 나눌 때 `cause_ranker`와 같이 쓴다.
- `/status`의 `tracing`: `{"langsmith": true/false, "project"}`. `false`면 분석의 `langsmith_run_id`가 `null`이라 6장의 피드백을 붙일 수 없다. **운영 AI 서버에 `LANGSMITH_API_KEY`가 있는지 인프라가 확인**한다(키 값은 응답에 나오지 않음).

## 4. T5. 모델 레지스트리 (MLflow)

**지금 구현 (12/3, 인프라: effect-deployment #23·#25·#26)**: 재학습 CronJob이 끝나면 실행 하나를 MLflow 실험 `effect-retrain`에 남긴다(지표, `verdict`·`data_until`·`code_version` 태그, `report.md`·`summary.json`·모델 파일). 모델은 `effect-cause-ranker`, `effect-similar-model`로 버전 등록되고 REPLACE인 후보에 `challenger` 별칭이 붙는다. **AI 서버는 MLflow를 읽지 않는다.** 서버는 이미지 안의 파일을 configmap(`RMA_CAUSE_RANKER`·`RMA_SIMILAR_MODEL`)으로 고르고, 교체는 2장 T2의 PR로 한다. 보는 법은 인프라 문서 `MLOps 기능 정리`(12/3)의 "MLflow 보기".

아래 표와 섀도 평가는 처음 설계다. `champion` 별칭과 서버의 MLflow 읽기, 섀도 평가는 **구현하지 않았다**(운영 데이터가 쌓인 뒤 단계).

| 항목 | 설계 |
|---|---|
| 등록 모델 | `effect-cause-ranker`, `effect-similar-model` (둘 다 JSON 한 개) |
| 버전에 붙일 것 | 재학습 `summary.json`의 지표(cause@1·@3 또는 hit@1·@5, 지금 모델 대비), `data_until`, 확인 구간, `code_version`, 학습 건수 |
| 별칭 | `champion`(운영) / `challenger`(후보). MLflow 2.x의 stage 대신 alias |
| 승격 절차 | 재학습 CronJob이 후보를 등록하고 REPLACE면 `challenger` → AI 담당이 리포트 확인, QA 책임자 승인 → `champion`을 새 버전으로 이동 |
| AI 서버가 읽는 법 | `RMA_CAUSE_RANKER=mlflow:effect-cause-ranker@champion`. **시작할 때** 받아 로컬에 두고, 이후 **10분마다** alias가 가리키는 버전을 확인해 바뀌면 교체(사례 갱신 `refresh`와 같은 방식). MLflow에 못 붙으면 이미지에 있는 파일로 계속하고 `/status`에 `unavailable: 이유` |
| 롤백 | `champion`을 이전 버전으로 되돌림. 10분 안에 반영, 급하면 pod 재시작 |
| 인프라 준비물 | MLflow 서버(백엔드 저장소 RDS 스키마 `mlflow`, 아티팩트 S3 `mlops/mlflow/`), AI pod → MLflow 네트워크, 재학습 Job의 등록 권한, AI 서버의 읽기 권한 |

### 섀도 평가 설계
- **끼울 곳**: 원인분석 단계에서 운영 모델로 순위를 낸 직후, 같은 상위 3개를 `challenger` 모델로도 재정렬한다. 유사 사례도 같은 방식이다. LLM 호출이 없고 추가 시간은 수 ms다.
- **저장**: 분석 응답에는 넣지 않는다(백엔드 계약 그대로). 구조화 로그 한 줄 `{"event": "shadow", "rma_id", "langsmith_run_id", "served": [3개], "shadow": [3개], "models"}`를 남기고 Loki(LGTM)로 모은다.
- **비교**: 주간 Job이 QA 판정(6장 피드백과 같은 기준)과 맞춰 운영·후보의 cause@1을 비교한다. 후보가 낫거나 같으면 승격 근거로 쓴다.
- **비용·지연**: 분석당 수 ms, 메모리는 모델 한 개(수 KB)만 늘어난다.

## 5. 인프라 질문에 대한 답 (요청서 4장)
1. **T1**: (가) `batch` 타깃. 서버 이미지와 배포 워크플로는 그대로다.
2. **T3**: 고정 스냅숏(SQLite, S3에서 내려받기). 지표와 허용폭은 2장 T3 표. LLM 끔, 노트북에서 3분 30초.
3. **소요·메모리**: 2장 표. 재학습 188초 / 534 MB, 관문 209초 / 851 MB, 분포 171초 / 442 MB.
4. **T6**: 6장.

## 6. T6. LangSmith 피드백·데이터셋 규약 (백엔드가 보냄)

- **붙일 실행**: 최상위 실행. `ai_analysis.langsmith_run_id`가 그 ID다(`rma_analysis RMA-xxxxx`). 노드별 실행 ID는 저장하지 않는다.
- **보낼 때**: QA가 원인 판정을 승인할 때, 재발 판정을 확정할 때. 그때 화면에 있던 분석의 run ID에 붙인다. 다시 분석한 뒤라면 새 분석의 ID다.
- **같은 판정을 고치면**: `feedback_id = uuid5(NAMESPACE_URL, f"{run_id}:{key}")`로 만들어, 같은 키는 덮어쓴다(`update_feedback`).

| 키 | 값 | 언제 |
|---|---|---|
| `cause_top1_match` | 1 / 0 (채택 원인 = AI 1순위) | 원인 승인 |
| `cause_top3_match` | 1 / 0 (채택 원인이 AI 상위 3개 안) | 원인 승인 |
| `qa_kept_default` | 1 / 0 (화면이 미리 고른 AI 1순위를 그대로 승인했는지) | 원인 승인 |
| `recurrence_match` | 1 / 0 (QA 재발 판정 = AI `recurrence_check.status`) | 재발 판정 확정 |
| `classification_match` | 1 / 0 (QA 재분류가 없으면 1) | 원인 승인 |

- 12/3 현재 백엔드가 보내는 키는 `cause_top1_match`, `cause_top3_match`, `recurrence_match` 3개다. `qa_kept_default`·`classification_match`는 아직 안 보낸다. 미리 고른 1순위 때문에 생기는 편향은 일별 집계(`app.ai_quality_daily`)에서 블라인드 표본 도입 뒤에 따로 잰다.
- `comment`에는 코드만 쓴다. 예: `adopted=DESMEAR_INSUFFICIENT ai_top3=DESMEAR_INSUFFICIENT,HANDLING_SCRATCH,ET_RETEST_MISJUDGE`. 원문·고객사명은 쓰지 않는다.
- `qa_kept_default`를 따로 두는 이유: 원인 판정 화면이 AI 1순위를 미리 "채택"으로 골라 둔다. 그대로 승인한 건까지 일치로 세면 운영 정확도가 실제보다 높게 나온다. 지표는 `qa_kept_default = 0`인 건(QA가 직접 고른 건)을 따로 본다.
- **틀린 사례 데이터셋**: `effect-rma-cause-misses`. `cause_top1_match = 0`일 때 백엔드가 예제를 하나 추가한다.
  - `inputs`: `{"rma_id", "as_of", "mode": "B"}`. **원문을 넣지 않는다.** AI가 DB에서 같은 시점으로 다시 분석할 수 있어 텍스트가 필요 없다(마스킹 텍스트보다 안전).
  - `outputs`: `{"cause_code": 채택 원인, "recurrence": QA 재발 판정 또는 null}`
  - `metadata`: `{"model_versions", "ai_top3", "decided_at"}`
- **T3 관문에서 쓸지**: 시연까지는 **쓰지 않는다**. 관문은 스냅숏에서 돌고, 이 데이터셋의 반품은 운영 DB에만 있다. 운영 데이터가 쌓이면 클러스터 Job(RDS 접근)으로 "틀렸던 사례를 새 버전이 맞히는지"를 따로 재는 것을 다음 단계로 둔다.
