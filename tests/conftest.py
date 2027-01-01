"""每个用例使用独立的临时 FTS5 文件，供工具线程和手册读取共享。"""
import threading

import pytest

from src import fulltext


@pytest.fixture
def fts_db(tmp_path, monkeypatch):
    path = str(tmp_path / "fts.db")
    monkeypatch.setenv("SECURITY_ENABLED", "false")
    monkeypatch.setenv("FTS_DB_PATH", path)
    monkeypatch.setattr(fulltext, "_tls", threading.local())
    monkeypatch.setattr(fulltext, "_conn", None)
    monkeypatch.setattr(fulltext, "_init_path", path)
    conn = fulltext.init_fts(path)
    try:
        yield conn
    finally:
        conn.close()
