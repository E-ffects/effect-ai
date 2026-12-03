"""Lightweight Plug & Play data adapter (Phase 2).

Provides:
1. Canonical return record schema + flexible CSV/JSON importer with custom column mapping
   so any manufacturing site can map its MES/ERP/Excel export without changing core code.
2. Cold-Start (Day 0) SOP / defect-code knowledge overlay so a newly onboarded domain can
   answer questions immediately before thousands of historical RMA records accumulate.
"""
from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field

DEFAULT_COLUMN_ALIASES = {
    "rma_id": ("rma_id", "rma", "id", "접수번호", "반품번호", "클레임번호"),
    "part_no": ("part_no", "product", "품번", "제품", "제품코드", "모델명"),
    "lot_id": ("lot_id", "lot", "로트", "로트번호", "배치"),
    "defect_major": ("defect_major", "major", "defect_type", "불량유형", "불량대분류", "대분류"),
    "defect_minor": ("defect_minor", "minor", "symptom", "소분류", "불량증상", "증상"),
    "symptom_text": ("symptom_text", "raw_text", "description", "상세내용", "고객원문", "내용"),
    "detection_stage": ("detection_stage", "stage", "발견단계", "발견공정", "공정"),
    "defect_qty": ("defect_qty", "qty", "불량수량", "수량"),
    "claim_date": ("claim_date", "opened_at", "date", "접수일", "발생일"),
    "root_cause": ("root_cause", "cause", "원인", "확정원인"),
    "corrective_action": ("corrective_action", "action", "대책", "시정조치"),
}


class CanonicalReturn(BaseModel):
    rma_id: str
    part_no: str = ""
    lot_id: str = ""
    defect_major: str = ""
    defect_minor: str = ""
    symptom_text: str = ""
    detection_stage: str = ""
    defect_qty: int = 0
    claim_date: str = ""
    root_cause: Optional[str] = None
    corrective_action: Optional[str] = None


class SopDocument(BaseModel):
    doc_id: str
    title: str
    content: str
    category: str = "SOP"
    tags: list[str] = Field(default_factory=list)


def _resolve_header_map(headers: list[str], column_map: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Map canonical field -> actual CSV column name."""
    normalized = {h.strip().lower().replace(" ", ""): h for h in headers if h}
    mapping: dict[str, str] = {}
    custom = column_map or {}
    for canonical, aliases in DEFAULT_COLUMN_ALIASES.items():
        if canonical in custom and custom[canonical] in headers:
            mapping[canonical] = custom[canonical]
            continue
        for alias in aliases:
            key = alias.lower().replace(" ", "")
            if key in normalized:
                mapping[canonical] = normalized[key]
                break
    return mapping


def parse_csv_returns(csv_text: str, column_map: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Parse any factory's CSV export into validated CanonicalReturn records."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    headers = list(reader.fieldnames or [])
    resolved = _resolve_header_map(headers, column_map)
    records: list[dict[str, Any]] = []
    errors: list[str] = []

    for idx, row in enumerate(reader, start=2):
        def _get(field: str) -> str:
            col = resolved.get(field)
            return (row.get(col) or "").strip() if col else ""

        rma_id = _get("rma_id") or f"IMPORT-{idx:05d}"
        qty_raw = re.sub(r"[^\d]", "", _get("defect_qty"))
        qty = int(qty_raw) if qty_raw else 0
        try:
            rec = CanonicalReturn(
                rma_id=rma_id,
                part_no=_get("part_no"),
                lot_id=_get("lot_id"),
                defect_major=_get("defect_major"),
                defect_minor=_get("defect_minor"),
                symptom_text=_get("symptom_text"),
                detection_stage=_get("detection_stage"),
                defect_qty=qty,
                claim_date=_get("claim_date"),
                root_cause=_get("root_cause") or None,
                corrective_action=_get("corrective_action") or None,
            )
            records.append(rec.model_dump())
        except Exception as exc:
            errors.append(f"row {idx}: {exc}")

    return {
        "headers": headers,
        "resolved_mapping": resolved,
        "count": len(records),
        "errors": errors,
        "records": records,
    }


def save_sop_overlay(docs: list[SopDocument], store_path: Path) -> int:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, dict[str, Any]] = {}
    if store_path.exists():
        try:
            for d in json.loads(store_path.read_text(encoding="utf-8")):
                existing[d["doc_id"]] = d
        except Exception:
            existing = {}
    for doc in docs:
        existing[doc.doc_id] = doc.model_dump()
    store_path.write_text(json.dumps(list(existing.values()), ensure_ascii=False, indent=2), encoding="utf-8")
    return len(existing)


def search_sop_overlay(query: str, store_path: Path, limit: int = 3) -> list[dict[str, Any]]:
    """Lightweight keyword overlap search over Day-0 uploaded SOP documents."""
    if not store_path.exists() or not query.strip():
        return []
    try:
        docs = json.loads(store_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    tokens = [t for t in re.split(r"[\s,./()]+", query.lower()) if len(t) >= 2]
    if not tokens:
        return []
    scored = []
    for d in docs:
        hay = f"{d.get('title', '')} {d.get('content', '')} {' '.join(d.get('tags') or [])}".lower()
        hits = sum(1 for tok in tokens if tok in hay)
        if hits:
            scored.append((hits / len(tokens), d))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [{"score": round(s, 3), **d} for s, d in scored[:limit]]
