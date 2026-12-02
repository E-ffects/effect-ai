"""Shared contract of the MLOps batch scripts (retrain.py, eval_gate.py, drift_report.py).

Spec: docs/mlops.md (from the infra request, 2026-12-02). Every script
- runs from the repository root as `python scripts/<name>.py`, configured by arguments and environment only;
- reads the database read-only (RMA_DATABASE_URL, else the local SQLite) and never writes to it;
- writes `report.md` (people) and `summary.json` (machines) into --out-dir (default results/<task>_<date>/);
- exits 0 when it finished (retrain: REPLACE or KEEP; drift: OK, WATCH or ALERT), 1 on an error, 2 when the
  regression gate fails.
Outputs hold RMA IDs and codes only: no customer text, customer names or personal data.
"""
import json
import os
import resource
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXIT_OK, EXIT_ERROR, EXIT_FAIL = 0, 1, 2


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def code_version():
    """Git SHA of the code: GIT_SHA (set at image build) or the checkout's HEAD."""
    if os.environ.get("GIT_SHA"):
        return os.environ["GIT_SHA"]
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                              timeout=5).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def out_dir(arg, task):
    path = Path(arg) if arg else ROOT / "results" / f"{task}_{datetime.now():%Y%m%d}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def max_rss_mb():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024)   # bytes on macOS, KiB on Linux


class Batch:
    """Times the run and writes report.md + summary.json. Use as a context manager around the work:

        with Batch("retrain", args.out_dir, data_until=until) as b:
            ...; b.verdict = "KEEP"; b.metrics = {...}; b.report = "..."; b.artifacts.append("x.json")
        sys.exit(b.exit_code)
    """

    def __init__(self, task, out, data_until=None):
        self.task, self.dir, self.data_until = task, out_dir(out, task), data_until
        self.verdict, self.metrics, self.report, self.artifacts, self.extra = None, {}, "", [], {}
        self.exit_code = EXIT_OK

    def __enter__(self):
        self.started_at, self._t0 = now(), time.time()
        return self

    def __exit__(self, kind, exc, tb):
        error = None
        if exc is not None:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                return False
            error = "".join(traceback.format_exception_only(kind, exc)).strip()
            traceback.print_exception(kind, exc, tb)
            self.exit_code, self.verdict = EXIT_ERROR, "ERROR"
        elapsed = round(time.time() - self._t0)
        resources = {"elapsed_s": elapsed, "max_rss_mb": max_rss_mb()}
        summary = {"task": self.task, "started_at": self.started_at, "finished_at": now(),
                   "data_until": self.data_until, "code_version": code_version(), "verdict": self.verdict,
                   "exit_code": self.exit_code, "metrics": self.metrics, "artifacts": ["report.md", *self.artifacts],
                   "resources": resources, **self.extra}
        if error:
            summary["error"] = error
        text = (self.report or f"# {self.task}\n\n실행 오류: {error}\n") + \
            f"\n---\n소요 {elapsed}초, 최대 메모리 {resources['max_rss_mb']} MB, 코드 {summary['code_version'] or '-'}\n"
        (self.dir / "report.md").write_text(text, encoding="utf-8")
        (self.dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(text)
        print(f"[{self.task}] verdict={self.verdict} exit={self.exit_code} out={self.dir}", file=sys.stderr)
        return True   # the error is in summary.json; the caller exits with exit_code
