#!/usr/bin/env bash
# Code-freeze package: the committed code only, as one zip.
#
#   scripts/make_submission.sh [output.zip]
#
# Uses `git archive`, so only tracked files go in: no .env (API keys), data/*.sqlite, __pycache__, .pytest_cache,
# virtualenvs or RAG caches (all in .gitignore). Refuses to run with uncommitted changes, runs the tests first,
# then lists anything suspicious that made it into the zip.
set -euo pipefail
cd "$(dirname "$0")/.."

OUT="${1:-dist/[울산_1반_2조]_effect-ai.zip}"

if [ -n "$(git status --porcelain)" ]; then
  echo "커밋하지 않은 변경이 있습니다. 커밋한 뒤 다시 실행하세요." >&2
  git status --short >&2
  exit 1
fi

# the first Python that has the test dependencies (PYTHON=... to choose one)
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for c in python3 python3.12 python3.11 python3.13; do
    if command -v "$c" >/dev/null && "$c" -c "import pytest, langgraph" 2>/dev/null; then PY="$c"; break; fi
  done
fi
if [ -z "$PY" ]; then
  echo "pytest와 requirements.txt가 설치된 Python을 찾지 못했습니다. PYTHON=경로 로 지정하세요." >&2
  exit 1
fi
echo "테스트 실행 ($PY)"
"$PY" -m pytest -q tests

mkdir -p "$(dirname "$OUT")"
git archive --format=zip --prefix=effect-ai/ -o "$OUT" HEAD

echo "만든 파일: $OUT ($(du -h "$OUT" | cut -f1), 파일 $(unzip -Z1 "$OUT" | grep -vc '/$')개, 커밋 $(git rev-parse --short HEAD))"
BAD=$(unzip -Z1 "$OUT" | grep -E '(^|/)(\.env$|\.env\.[^e]|__pycache__/|\.pytest_cache/|\.venv/|venv/)|\.(sqlite3?|db|pyc)$' || true)
if [ -n "$BAD" ]; then
  echo "들어가면 안 되는 파일이 있습니다:" >&2
  echo "$BAD" >&2
  exit 1
fi
echo "확인: .env·데이터·캐시 파일 없음"

# sample data beside the code (the announcement asks for the data the service needs, as small as possible)
DATA_OUT="${OUT%.zip}_data.zip"
if [ -f data/pcb_rma_v6.sqlite ]; then
  rm -f "$DATA_OUT"
  zip -q -9 -j "$DATA_OUT" data/pcb_rma_v6.sqlite data/README.md
  echo "데이터 파일: $DATA_OUT ($(du -h "$DATA_OUT" | cut -f1)). 풀어서 data/ 에 둔다"
else
  echo "data/pcb_rma_v6.sqlite가 없어 데이터 zip은 만들지 않았습니다." >&2
fi
