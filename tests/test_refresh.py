"""Changes made while the service runs reach the analysis and the chat index (rma_agent/agents/runtime.py):
POST /cases/refresh reloads cases and master tables; the periodic check refreshes when the source tables changed."""
import sqlite3

import pytest

from rma_agent.agents import runtime


@pytest.fixture
def tiny(tmp_path, monkeypatch):
    """A small DB with the tables the fingerprint reads, and get_runtime() pointing at it."""
    path = tmp_path / "tiny.sqlite"
    db = sqlite3.connect(path)
    for t in runtime.WHOLE:
        db.execute(f"create table {t} (id text, name text)")
        db.execute(f"insert into {t} values ('A', '원래')")
    for t, col in runtime.GROWING.items():
        extra = ", implemented_at text" if t == "corrective_action" else ""
        db.execute(f"create table {t} (id text, {col} text{extra})")
    db.commit()
    conn = sqlite3.connect(path)
    monkeypatch.setattr(runtime, "get_runtime", lambda: type("R", (), {"conn": conn})())
    monkeypatch.setattr(runtime, "_watch", dict(runtime._watch, fingerprint=None))
    return db


def test_check_refreshes_only_when_the_source_changed(tiny):
    calls = []
    assert runtime.check_once(lambda: calls.append(1)) and runtime.watch_status()["reason"] == "startup"
    assert not runtime.check_once(lambda: calls.append(1))            # nothing changed
    tiny.execute("update cause_master set name='필요 근거 바뀜'")      # a master row edited in the DB
    tiny.commit()
    assert runtime.check_once(lambda: calls.append(1))
    tiny.execute("insert into corrective_action values ('CA-9', '2026-12-02', null)")   # Spring registered an action
    tiny.commit()
    assert runtime.check_once(lambda: calls.append(1))
    tiny.execute("update corrective_action set implemented_at='2026-12-03'")            # and implemented it
    tiny.commit()
    assert runtime.check_once(lambda: calls.append(1)) and len(calls) == 4
    assert runtime.watch_status()["reason"] == "periodic check: source changed"


def test_refresh_reloads_the_master_tables(monkeypatch):
    rt = runtime.get_runtime()
    before = rt.masters
    monkeypatch.setattr(runtime, "load_masters", lambda conn: {"reloaded": True, **before})
    rt.refresh()
    assert rt.masters.get("reloaded")
    monkeypatch.undo()
    rt.refresh()
    assert "reloaded" not in rt.masters


def test_post_refresh_is_recorded_so_the_check_does_not_repeat_it():
    import rma_agent
    rma_agent.refresh_cases()
    assert runtime.watch_status()["reason"] == "POST /cases/refresh"
    assert not runtime.check_once(lambda: pytest.fail("refreshed again without a change"))


def test_watch_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("RMA_REFRESH_CHECK_S", "0")
    assert runtime.watch(lambda: None) is None and runtime.watch_status()["interval_s"] == 0
