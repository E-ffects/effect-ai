"""Externalized RBAC policy loader for Plug & Play deployments (Phase 3).

Defaults to rma_agent/profiles/rbac_default.json; override via RMA_RBAC_POLICY env var.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

PROFILES_DIR = Path(__file__).resolve().parent / "profiles"
DEFAULT_POLICY_PATH = PROFILES_DIR / "rbac_default.json"
_RMA_CASE_RE = re.compile(r"^/rmas/RMA-\d{4,6}/case$")

_lock = threading.Lock()
_cached_key: str | None = None
_cached_policy: dict[str, Any] | None = None


def _resolve_path(spec: str | None = None) -> Path:
    raw = (spec if spec is not None else os.environ.get("RMA_RBAC_POLICY", "")).strip()
    if not raw:
        return DEFAULT_POLICY_PATH
    p = Path(raw)
    if p.exists():
        return p
    candidate = PROFILES_DIR / (raw if raw.endswith(".json") else f"{raw}.json")
    if candidate.exists():
        return candidate
    raise FileNotFoundError(f"RBAC policy not found: {raw!r}")


def get_policy() -> dict[str, Any]:
    global _cached_key, _cached_policy
    key = os.environ.get("RMA_RBAC_POLICY", "").strip()
    with _lock:
        if _cached_policy is None or _cached_key != key:
            path = _resolve_path(key)
            _cached_policy = json.loads(path.read_text(encoding="utf-8"))
            _cached_key = key
        return _cached_policy


def is_path_allowed(role: str, path: str) -> bool:
    role_cfg = (get_policy().get("roles") or {}).get(role)
    if not role_cfg:
        return False
    if _RMA_CASE_RE.match(path):
        return bool(role_cfg.get("allow_rma_case", True))
    return path in (role_cfg.get("allowed_paths") or [])


def hidden_fields_for(role: str) -> set[str]:
    role_cfg = (get_policy().get("roles") or {}).get(role) or {}
    return set(role_cfg.get("hidden_fields") or [])
