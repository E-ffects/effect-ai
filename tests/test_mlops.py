"""MLOps batch contract (docs/mlops.md): summary.json fields and exit codes, the gate comparison, PSI."""
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mlops_common  # noqa: E402
from drift_report import conf_bin, psi  # noqa: E402
from eval_gate import compare  # noqa: E402


def test_batch_writes_report_and_summary(tmp_path):
    with mlops_common.Batch("retrain", tmp_path, data_until="2026-12-01") as b:
        b.verdict, b.metrics, b.report = "KEEP", {"cause": {"verdict": "KEEP"}}, "# 재학습\n"
        b.artifacts.append("cause_ranker_2026-12-01.json")
    s = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert {"task", "started_at", "finished_at", "data_until", "code_version", "verdict", "metrics", "artifacts",
            "resources"} <= set(s)
    assert s["verdict"] == "KEEP" and s["exit_code"] == b.exit_code == 0
    assert s["artifacts"] == ["report.md", "cause_ranker_2026-12-01.json"]
    assert (tmp_path / "report.md").read_text(encoding="utf-8").startswith("# 재학습")


def test_batch_error_is_exit_1_with_the_error_in_the_summary(tmp_path):
    with mlops_common.Batch("drift", tmp_path) as b:
        raise RuntimeError("db down")
    s = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert b.exit_code == mlops_common.EXIT_ERROR == 1
    assert s["verdict"] == "ERROR" and "db down" in s["error"]


BASE = {"metrics": {"cause@1": {"value": 0.9, "tolerance": 0.01}, "pii_left_contacts": {"value": 0, "tolerance": 0}}}


@pytest.mark.parametrize("measured, failed", [
    ({"cause@1": 0.891, "pii_left_contacts": 0}, []),                    # within tolerance
    ({"cause@1": 0.889, "pii_left_contacts": 0}, ["cause@1"]),           # dropped more than 1%p
    ({"cause@1": 0.95, "pii_left_contacts": 1}, ["pii_left_contacts"]),  # lower is better: any contact left fails
])
def test_gate_fails_only_beyond_the_tolerance(measured, failed):
    assert compare(measured, BASE)[1] == failed


def test_psi_is_zero_for_the_same_distribution_and_grows_with_the_shift():
    a = Counter({"ELEC01": 50, "ELEC02": 50})
    assert psi(a, Counter({"ELEC01": 5, "ELEC02": 5})) == 0
    small, large = psi(a, Counter({"ELEC01": 55, "ELEC02": 45})), psi(a, Counter({"ELEC01": 90, "ELEC02": 10}))
    assert 0 < small < 0.1 < large
    assert psi(a, Counter()) is None
    assert [conf_bin(c) for c in (0.3, 0.6, 0.8, 0.95)] == ["<0.5", "0.5~0.7", "0.7~0.9", ">=0.9"]
