"""Shared resources for one service process: DB connection, case library, process baseline, master tables.

Loaded once (about 0.3 s) and reused by every analysis. refresh() reloads everything that can change while the service
runs: approved cases, the master tables (cause / symptom / escape criteria, QA evidence rules) and the process baseline.
It runs when Spring stores a QA decision (POST /cases/refresh) and when the periodic check finds the source tables
changed (watch(): Spring did not call, the call was lost while this server restarted, or a master table was edited in
the DB directly). Corrective actions and investigations are read from the DB at every analysis; the chat retrieval
index (rag) is rebuilt by the caller after a refresh.
"""
import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from ..asof import AsOfStore, CaseLibrary
from ..db import connect
from ..tools.process import ProcessBaseline


def load_masters(conn):
    q = lambda sql: {r[0]: dict(r) for r in conn.execute(sql)}
    masters = {
        "causes": q("select cause_code, * from cause_master"),
        "escapes": q("select escape_code, * from escape_master"),
        "processes": q("select process_id, * from process_master"),
        "symptoms": q("select minor_code, * from symptom_definition"),
        "characteristics": q("select characteristic_id, * from special_characteristic"),
        "requirements": q("select cause_code, * from qa_causal_requirement"),
        "equipment_process": {r[0]: r[1] for r in conn.execute("select equipment_id, process_id from equipment_master")},
    }
    from . import llm   # LLM texts naming a cause the facts do not hold are rejected
    llm.set_known_names({code: c.get("cause_name") for code, c in masters["causes"].items()})
    return masters


class Runtime:
    def __init__(self, db_path=None):
        self.conn = connect(db_path, threads=True)
        self.masters = load_masters(self.conn)
        self.library = CaseLibrary(self.conn)
        self.baseline = ProcessBaseline(self.conn)

    def store(self, as_of, subject=None):
        return AsOfStore(self.conn, as_of, self.library, subject)

    def refresh(self):
        self.masters = load_masters(self.conn)
        self.library = CaseLibrary(self.conn)
        self.baseline = ProcessBaseline(self.conn)
        try:  # masking keeps the master words as protected terms
            from .. import privacy
            privacy.reset_domain_terms()
        except Exception:
            pass
        return len(self.library.as_of("9999"))


_runtime = None
_lock = threading.Lock()


def get_runtime():
    global _runtime
    with _lock:
        if _runtime is None:
            _runtime = Runtime()
        return _runtime


# ---------- periodic change check (safety net for POST /cases/refresh)
# Small reference tables: every row. Growing tables: row count and latest time (rows are added, not edited).
WHOLE = ["cause_master", "escape_master", "symptom_definition", "qa_causal_requirement", "special_characteristic",
         "process_master", "equipment_master"]
GROWING = {
    "cause_assessment": "approved_at", "claim_cause": "decided_at", "symptom_assessment": "created_at",
    "corrective_action": "selected_at", "investigation": "opened_at",
}
CHECK_INTERVAL_S = 300    # RMA_REFRESH_CHECK_S; 0 turns the check off. A check is a few ms; a refresh (only when
                          # something changed) about 0.7 s plus embedding the new documents
log = logging.getLogger(__name__)
_watch = {"interval_s": None, "checked_at": None, "refreshed_at": None, "reason": None, "fingerprint": None}


def fingerprint(conn):
    """One hash of what refresh() and the chat index depend on. Changes when a QA decision, an intake label, a corrective
    action (including when it is implemented) or an investigation is added, or any master row is edited."""
    h = hashlib.sha256()
    for table in WHOLE:
        for row in conn.execute(f"select * from {table} order by 1"):
            h.update(repr(tuple(row)).encode())
    for table, col in GROWING.items():
        h.update(repr(tuple(conn.execute(f"select count(*), max({col}) from {table}").fetchone())).encode())
    h.update(repr(tuple(conn.execute("select max(implemented_at) from corrective_action").fetchone())).encode())
    return h.hexdigest()


def _now():
    return datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")   # KST like the rest of the API


def mark_refreshed(reason):
    """Record a refresh (POST /cases/refresh or the periodic check) so the next check compares against it."""
    try:
        _watch.update(fingerprint=fingerprint(get_runtime().conn), refreshed_at=_now(), reason=reason)
    except Exception as exc:  # the check will simply refresh again next time
        log.warning("source fingerprint not recorded: %s", exc)


def check_once(on_change):
    """Compare the source tables with the last refresh; call on_change() when they differ. Returns True if refreshed."""
    fp = fingerprint(get_runtime().conn)
    _watch["checked_at"] = _now()
    if _watch["fingerprint"] is not None and fp == _watch["fingerprint"]:
        return False
    first = _watch["fingerprint"] is None
    on_change()
    _watch.update(fingerprint=fp, refreshed_at=_now(), reason="startup" if first else "periodic check: source changed")
    return True


def watch(on_change, interval_s=None):
    """Start a daemon thread that runs check_once every interval_s (RMA_REFRESH_CHECK_S, default 5 min)."""
    interval_s = int(os.environ.get("RMA_REFRESH_CHECK_S", CHECK_INTERVAL_S) if interval_s is None else interval_s)
    _watch["interval_s"] = interval_s
    if interval_s <= 0:
        return None

    def loop():
        while True:
            time.sleep(interval_s)
            try:
                if check_once(on_change):
                    log.info("source tables changed: cases, masters and chat index refreshed")
            except Exception:
                log.exception("periodic refresh check failed")

    thread = threading.Thread(target=loop, name="refresh-check", daemon=True)
    thread.start()
    return thread


def watch_status():
    """For /health: interval, last check, last refresh and why."""
    return {k: v for k, v in _watch.items() if k != "fingerprint"}
